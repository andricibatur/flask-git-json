#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JADWAL CETAK - jadwal berulang yang dicetak ke RawBT (Termux)

Pakai   : python jadwal.py            -> mode menu (ketik huruf menu)
          python jadwal.py cetak      -> langsung cetak (cocok untuk alias)
Hanya memakai modul bawaan Python.

Aturan cetak:
  - satu jadwal hanya dicetak 1x per hari (tidak bisa dobel)
  - jadwal terlewat baru ikut dicetak saat terlewat kelipatan 4 hari
    (4, 8, 12, ...), dengan tulisan besar "TERLEWAT N HARI" di paling atas
  - tidak ada header hari/tanggal di cetakan
"""
import base64
import calendar
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time
import unicodedata
from datetime import date, datetime, timedelta

# ================= PENGATURAN =================
DB = os.environ.get("JADWAL_DB", os.path.join(os.path.expanduser("~"), "jadwal.db"))
LEBAR = 32                  # kertas 58mm = 32, kertas 80mm = 48
PAKET_RAWBT = "ru.a402d.rawbtprinter"
BATAS_TELAT_HARI = 28       # lebih lama dari ini otomatis dicatat "terlewat" (ditutup)
KELIPATAN_TERLEWAT = 4      # jadwal terlewat hanya ikut dicetak jika terlewat 4, 8, 12, ... hari
BARIS_KOSONG_AKHIR = 3      # baris kosong di ujung cetakan (untuk disobek)
JAM_BAWAAN = "08:00"        # jam jika tidak diisi saat tambah cepat
HURUF_BESAR = True          # judul/hari/tanggal dibesarkan & ditebalkan (ESC/POS); False = teks polos
JEDA_CETAK = 3              # detik jeda SETELAH kertas selesai keluar, sebelum cetak berikutnya
DETIK_PER_BARIS = 0.15      # perkiraan waktu printer mencetak 1 baris
MIN_DIGIT_POLOS = 5         # angka TANPA tanda (Rp/titik ribuan/rb/jt) baru dijumlah jika >= segini digit
PENANDA_ISI = "-"           # tanda di depan tiap baris catatan di kertas (mis. "[ ]" agar bisa dicentang pulpen)
JANGKAUAN_AGENDA = 7        # "minggu depan" di agenda = lusa sampai H+7
# ==============================================

HARI = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]
HARI_PANJANG = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
BULAN = ["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli",
         "Agustus", "September", "Oktober", "November", "Desember"]
BULAN_PENDEK = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]
KODE = re.compile(r"^(\d+)([tmbx]?)$", re.I)

SKEMA = """
CREATE TABLE IF NOT EXISTS jadwal(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  judul TEXT NOT NULL,
  catatan TEXT DEFAULT '',   -- isi jadwal, boleh banyak baris
  jam TEXT DEFAULT '08:00',
  tipe TEXT NOT NULL,        -- sekali|harian|mingguan|bulanan|tahunan|interval
  param TEXT DEFAULT '',     -- mingguan: '0,2,4' | bulanan: tanggal | interval: N hari
  mulai TEXT NOT NULL,
  akhir TEXT,
  aktif INTEGER DEFAULT 1,
  terakhir TEXT,             -- tanggal terakhir yang sudah diproses
  dibuat TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kejadian(
  id INTEGER PRIMARY KEY AUTOINCREMENT,   -- ini ID yang tercetak di kertas
  jadwal_id INTEGER NOT NULL,
  tgl_asal TEXT NOT NULL,
  tgl TEXT NOT NULL,
  jam TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'menunggu', -- menunggu|selesai|batal|terlewat
  dicetak INTEGER DEFAULT 0,               -- sudah berapa kali dicetak
  dicetak_tgl TEXT,                        -- tanggal cetak terakhir (maks 1x per hari)
  ditutup TEXT
);
CREATE TABLE IF NOT EXISTS log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  waktu TEXT NOT NULL,
  jadwal_id INTEGER NOT NULL,
  kejadian_id INTEGER,
  aksi TEXT NOT NULL,
  detail TEXT DEFAULT ''
);
"""


# ---------------------------------------------------------------- dasar
def koneksi():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.executescript(SKEMA)
    migrasi(c)
    migrasi_batch(c)
    migrasi_tabungan(c)
    return c


def migrasi(c):
    """Database lama: tambah kolom dicetak_tgl, isi dari riwayat cetak yang sudah ada."""
    kolom = [r["name"] for r in c.execute("PRAGMA table_info(kejadian)")]
    if "dicetak_tgl" in kolom:
        return
    c.execute("ALTER TABLE kejadian ADD COLUMN dicetak_tgl TEXT")
    c.execute("""UPDATE kejadian SET dicetak_tgl = (
                   SELECT substr(MAX(waktu), 1, 10) FROM log
                   WHERE log.kejadian_id = kejadian.id AND log.aksi = 'dicetak')
                 WHERE dicetak > 0""")
    c.commit()


def migrasi_batch(c):
    """Kolom batch: penanda jadwal yang masuk lewat satu kali bulk."""
    kolom = [r["name"] for r in c.execute("PRAGMA table_info(jadwal)")]
    if "batch" not in kolom:
        c.execute("ALTER TABLE jadwal ADD COLUMN batch INTEGER")
        c.commit()


def hari_ini():
    return date.today()


def sekarang():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fmt_tgl(d):
    return f"{HARI[d.weekday()]} {d:%d/%m/%Y}"


def ascii_aman(s):
    """Printer thermal sering tidak paham karakter non-ASCII."""
    s = unicodedata.normalize("NFKD", s)
    return s.encode("ascii", "ignore").decode()


def bungkus(teks, lebar=None, awal="", lanjut=""):
    lebar = lebar or LEBAR
    r = textwrap.wrap(str(teks), lebar, initial_indent=awal, subsequent_indent=lanjut)
    return r or [awal.rstrip()]


def kv(label, nilai, lb=6, lebar=None):
    awal = f"{label:<{lb}}: "
    return bungkus(nilai, lebar, awal=awal, lanjut=" " * len(awal))


def fmt_tgl_panjang(d):
    return f"{HARI_PANJANG[d.weekday()]}, {d.day} {BULAN_PENDEK[d.month - 1]} {d.year}"


def tebal(s):
    return f"\x1b\x45\x01{s}\x1b\x45\x00" if HURUF_BESAR else s


# perintah ukuran huruf ESC/POS (GS !) : (kode, pengali lebar)
UKURAN = {"1x2": ("\x1d\x21\x01", 1), "2x2": ("\x1d\x21\x11", 2)}


def teks_besar(teks, ukuran="2x2", tengah=True):
    """Baris-baris huruf besar + tebal. HURUF_BESAR=False -> teks polos."""
    kode, w = UKURAN[ukuran] if HURUF_BESAR else ("", 1)
    lebar = LEBAR // w
    out = []
    for b in bungkus(teks, lebar):
        if tengah:
            b = " " * ((lebar - len(b)) // 2) + b
        if HURUF_BESAR:
            b = kode + "\x1b\x45\x01" + b + "\x1d\x21\x00\x1b\x45\x00"
        out.append(b)
    return out


def jeda(detik, pesan):
    n = int(detik + 0.999)
    for s in range(n, 0, -1):
        print(f"\r{pesan} - lanjut dalam {s} dtk   ", end="", flush=True)
        time.sleep(1)
    print("\r" + " " * 50 + "\r", end="", flush=True)


def catat(c, jid, kid, aksi, detail=""):
    c.execute(
        "INSERT INTO log(waktu,jadwal_id,kejadian_id,aksi,detail) VALUES(?,?,?,?,?)",
        (sekarang(), jid, kid, aksi, detail),
    )


def ulang_teks(j):
    t, p = j["tipe"], j["param"] or ""
    if t == "sekali":
        return "Sekali"
    if t == "harian":
        return "Setiap hari"
    if t == "mingguan":
        return "Tiap " + ", ".join(HARI[int(x)] for x in p.split(",") if x != "")
    if t == "bulanan":
        return f"Tiap bulan tgl {p}"
    if t == "nbulan":
        n, tg = p.split(",")
        return f"Tiap bulan tgl {tg}" if n == "1" else f"Tiap {n} bulan tgl {tg}"
    if t == "tahunan":
        return "Tiap tahun" if p in ("", "1") else f"Tiap {p} tahun"
    if t == "interval":
        n = int(p or 1)
        if n % 7 == 0:
            return "Tiap minggu" if n == 7 else f"Tiap {n // 7} minggu"
        return f"Tiap {n} hari"
    return t


# ----------------------------------------------------- isi & nominal uang
# Angka dianggap NOMINAL hanya jika:
#   - diawali Rp            : Rp5000, Rp 5.000
#   - memakai titik ribuan  : 15.000  1.500.000
#   - memakai satuan        : 15rb  15 ribu  15k  1,5jt  2 juta
#   - angka polos >= MIN_DIGIT_POLOS digit (tidak berawalan 0): 150000
# Angka biasa (3, 2 kali, lantai 12, 2026), jam (07:30), tanggal (10/3/26),
# dan nomor telepon (0812...) TIDAK dijumlah. Baris yang diawali "total" dilewati.
POLA_NOMINAL = re.compile(
    r"(?<![\w/:.,-])"
    r"(?P<rp>rp\.?\s*)?"
    r"(?P<n>\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?)"
    r"(?P<sat>\s*(?:rb|ribu|jt|juta|k)\b)?"
    r"(?![\w/:])",
    re.I,
)
POLA_GRUP = re.compile(r"\d{1,3}(?:[.,]\d{3})+")


def rupiah(n):
    return "Rp " + f"{n:,}".replace(",", ".")


def hitung_nominal(teks):
    """-> (total, jumlah nominal yang dihitung)"""
    total, jumlah = 0.0, 0
    for baris in (teks or "").splitlines():
        if re.match(r"\s*(sub)?total\b", baris, re.I):
            continue
        for m in POLA_NOMINAL.finditer(baris):
            rp, angka = m.group("rp"), m.group("n")
            sat = (m.group("sat") or "").strip().lower()
            grup = POLA_GRUP.fullmatch(angka) is not None
            nilai = float(re.sub(r"[.,]", "", angka)) if grup else float(angka.replace(",", "."))
            if sat:
                nilai *= 1_000_000 if sat in ("jt", "juta") else 1000
            elif not (rp or grup):
                bulat = re.split(r"[.,]", angka)[0]
                if len(bulat) < MIN_DIGIT_POLOS or bulat.startswith("0"):
                    continue
            if nilai <= 0:
                continue
            total += nilai
            jumlah += 1
    return int(round(total)), jumlah


# penanda yang sudah diketik sendiri di awal baris: - * 1. 2)
POLA_PENANDA = re.compile(r"^(?:[-*\u2022]|\d{1,2}[.)])(?:\s+|$)")


def baris_isi(teks):
    """Satu baris catatan -> baris kertas: ada penanda di depan, baris lanjutan menjorok rapi."""
    teks = teks.strip()
    m = POLA_PENANDA.match(teks)
    if m:                                   # sudah ada penanda sendiri -> dipakai
        tanda = m.group(0).strip().replace("\u2022", "-")
        teks = teks[m.end():]
    else:
        tanda = PENANDA_ISI
    awal = tanda + " " if tanda else ""
    return bungkus(teks, awal=awal, lanjut=" " * len(awal))


def blok_isi(catatan):
    """Isi jadwal untuk kertas: tiap baris diberi penanda + TOTAL jika ada nominal."""
    if not catatan or not catatan.strip():
        return []
    out = [tebal("CATATAN:")]
    for b in catatan.splitlines():
        if b.strip():
            out += baris_isi(b)
    total, n = hitung_nominal(catatan)
    if n:
        out.append(" " * (LEBAR - 20) + "-" * 20)
        out.append(tebal(f"{'TOTAL':<8}{rupiah(total):>{LEBAR - 8}}"))
    return out


def tampil_isi(catatan, indent="   "):
    """Isi jadwal di layar + TOTAL jika ada nominal."""
    if not catatan or not catatan.strip():
        return
    for b in catatan.splitlines():
        if b.strip():
            print(indent + b.strip())
    total, n = hitung_nominal(catatan)
    if n:
        print(f"{indent}TOTAL: {rupiah(total)}  ({n} nominal)")


def baca_isi():
    """Isi banyak baris. Enter = baris baru, baris kosong = selesai."""
    baris = []
    while True:
        try:
            s = input("  | ")
        except EOFError:
            break
        if not s.strip():
            break
        baris.append(s.strip())
    return "\n".join(baris)


# ---------------------------------------------------------------- input
def tanya(label, default=""):
    try:
        s = input(label + (f" [{default}]" if default else "") + ": ").strip()
    except EOFError:
        return default
    return s or default


def baca_jam(s):
    s = s.strip()
    if re.match(r"^\d{1,2}$", s):
        s += ":00"
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if not m:
        return None
    h, mn = int(m.group(1)), int(m.group(2))
    if h > 23 or mn > 59:
        return None
    return f"{h:02d}:{mn:02d}"


def baca_tgl(s, default=None):
    s = s.strip().lower()
    if not s:
        return default
    if s in ("h", "hari ini"):
        return hari_ini()
    if s in ("b", "besok"):
        return hari_ini() + timedelta(days=1)
    if re.match(r"^[+-]\d+$", s):
        return hari_ini() + timedelta(days=int(s))
    m = re.match(r"^h(\d+)$", s)
    if m:                                   # h0 = hari ini, h1 = besok, dst
        return hari_ini() + timedelta(days=int(m.group(1)))
    m = re.match(r"^(\d{1,2})[/-](\d{1,2})$", s)
    if m:                                   # tanggal tanpa tahun -> tahun ini
        try:
            return date(hari_ini().year, int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def baca_hari(s):
    hasil = set()
    for t in re.split(r"[,\s]+", s.lower().strip()):
        if not t:
            continue
        if t.isdigit():
            if 1 <= int(t) <= 7:
                hasil.add(int(t) - 1)
            continue
        if len(t) >= 3:
            for i, nm in enumerate(HARI_PANJANG):
                if nm.lower().startswith(t[:3]):
                    hasil.add(i)
    return sorted(hasil)


# ------------------------------------------------------- aturan berulang
def cocok(j, d):
    """Apakah tanggal d adalah hari jatuh tempo jadwal j?"""
    mulai = date.fromisoformat(j["mulai"])
    if d < mulai:
        return False
    if j["akhir"] and d > date.fromisoformat(j["akhir"]):
        return False
    t = j["tipe"]
    hari_dlm_bulan = calendar.monthrange(d.year, d.month)[1]
    if t == "sekali":
        return d == mulai
    if t == "harian":
        return True
    if t == "interval":
        n = max(1, int(j["param"] or 1))
        return (d - mulai).days % n == 0
    if t == "mingguan":
        hari = [int(x) for x in (j["param"] or "").split(",") if x != ""]
        return d.weekday() in hari
    if t == "bulanan":
        tg = int(j["param"] or mulai.day)
        return d.day == min(tg, hari_dlm_bulan)
    if t == "nbulan":
        n, tg = (int(x) for x in j["param"].split(","))
        selisih = (d.year - mulai.year) * 12 + d.month - mulai.month
        return selisih % n == 0 and d.day == min(tg, hari_dlm_bulan)
    if t == "tahunan":
        n = int(j["param"] or 1)
        return ((d.year - mulai.year) % n == 0 and d.month == mulai.month
                and d.day == min(mulai.day, hari_dlm_bulan))
    return False


def sinkron(c):
    """Munculkan kejadian yang jatuh tempo sampai hari ini, tutup yang sudah terlalu lama."""
    hi = hari_ini()
    for j in c.execute("SELECT * FROM jadwal WHERE aktif=1").fetchall():
        d = (date.fromisoformat(j["terakhir"]) + timedelta(days=1)) if j["terakhir"] \
            else date.fromisoformat(j["mulai"])
        while d <= hi:
            if cocok(j, d) and not c.execute(
                    "SELECT 1 FROM kejadian WHERE jadwal_id=? AND tgl_asal=?",
                    (j["id"], d.isoformat())).fetchone():
                cur = c.execute(
                    "INSERT INTO kejadian(jadwal_id,tgl_asal,tgl,jam) VALUES(?,?,?,?)",
                    (j["id"], d.isoformat(), d.isoformat(), j["jam"]),
                )
                catat(c, j["id"], cur.lastrowid, "muncul", d.isoformat())
            d += timedelta(days=1)
        c.execute("UPDATE jadwal SET terakhir=? WHERE id=?", (hi.isoformat(), j["id"]))

    batas = (hi - timedelta(days=BATAS_TELAT_HARI)).isoformat()
    for k in c.execute("SELECT * FROM kejadian WHERE status='menunggu' AND tgl < ?", (batas,)).fetchall():
        c.execute("UPDATE kejadian SET status='terlewat', ditutup=? WHERE id=?", (sekarang(), k["id"]))
        catat(c, k["jadwal_id"], k["id"], "terlewat", f"lewat lebih dari {BATAS_TELAT_HARI} hari")

    # jadwal sekali yang sudah tuntas, atau seri yang sudah lewat tanggal akhir -> nonaktif
    c.execute("""UPDATE jadwal SET aktif=0 WHERE aktif=1 AND (
                   tipe='sekali' AND EXISTS (SELECT 1 FROM kejadian
                                             WHERE jadwal_id=jadwal.id AND tgl_asal=jadwal.mulai)
                 OR akhir IS NOT NULL AND akhir < ?)
                 AND NOT EXISTS (SELECT 1 FROM kejadian WHERE jadwal_id=jadwal.id AND status='menunggu')""",
              (hi.isoformat(),))
    c.commit()


# ---------------------------------------------------------------- cetak
def cetak_teks(teks):
    teks = ascii_aman(teks).rstrip("\n") + "\n" * (BARIS_KOSONG_AKHIR + 1)
    if HURUF_BESAR:
        teks = "\x1b@" + teks          # reset printer ke keadaan awal
    if not shutil.which("am"):
        print("\n[perintah 'am' tidak ada - tampil di layar saja]\n")
        print(re.sub(r"\x1b@|\x1b[Ea].|\x1d!.", "", teks, flags=re.S))
        return True
    b64 = base64.b64encode(teks.encode()).decode()
    cmd = ["am", "start", "-a", "android.intent.action.VIEW",
           "-d", f"rawbt:base64,{b64}", "-p", PAKET_RAWBT]
    r = subprocess.run(cmd, capture_output=True, text=True)
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 or "Error" in out:
        print("Gagal membuka RawBT:", out.strip())
        return False
    return True


def cetak_bertahap(daftar):
    """Kirim satu per satu ke RawBT, dengan jeda supaya kertas sempat disobek.
    Jeda = JEDA_CETAK + perkiraan waktu cetak. Ctrl+C untuk berhenti.
    Mengembalikan jumlah yang berhasil terkirim."""
    terkirim = 0
    try:
        for i, teks in enumerate(daftar):
            if not cetak_teks(teks):
                break
            terkirim += 1
            if i < len(daftar) - 1:
                tunggu = JEDA_CETAK + len(teks.splitlines()) * DETIK_PER_BARIS
                jeda(tunggu, f"Sobek kertas ({terkirim}/{len(daftar)})")
    except KeyboardInterrupt:
        print("\nDihentikan.")
    return terkirim


def antrean(c):
    return c.execute(
        """SELECT k.*, j.judul, j.catatan, j.tipe, j.param, j.proyek, j.nabung, j.setor
           FROM kejadian k JOIN jadwal j ON j.id=k.jadwal_id
           WHERE k.status='menunggu' AND k.tgl <= ?
           ORDER BY k.tgl, k.jam, k.id""",
        (hari_ini().isoformat(),),
    ).fetchall()


def hari_telat(k):
    """Sudah berapa hari lewat dari tanggal jatuh tempo (0 = belum terlewat)."""
    return max(0, (hari_ini() - date.fromisoformat(k["tgl"])).days)


def sudah_dicetak_hari_ini(k):
    """Satu jadwal hanya boleh dicetak 1x per hari. Besok boleh lagi kalau belum selesai."""
    return k["dicetak_tgl"] == hari_ini().isoformat()


def waktunya_cetak(k):
    """Hari ini -> selalu. Terlewat -> hanya jika terlewat 4, 8, 12, ... hari."""
    telat = hari_telat(k)
    return telat == 0 or telat % KELIPATAN_TERLEWAT == 0


def hari_ke_cetak_berikut(k):
    """Berapa hari lagi sampai jadwal terlewat ini ikut tercetak (kelipatan berikutnya)."""
    telat = hari_telat(k)
    return KELIPATAN_TERLEWAT - telat % KELIPATAN_TERLEWAT


def teks_item(k, ulang=False):
    """Satu jadwal di kertas: status & ID -> JUDUL besar -> waktu -> catatan -> kode aksi."""
    d = date.fromisoformat(k["tgl"])
    telat = hari_telat(k)
    kid = k["id"]
    ke = (k["dicetak"] or 0) + 1
    lb = 7

    out = ["=" * LEBAR]
    if telat:                                           # penanda besar jika terlewat
        out += teks_besar("TERLEWAT", "2x2")
        out += teks_besar(f"{telat} HARI", "2x2")
        out.append("-" * LEBAR)
    kepala = [f"ID {kid}"]
    if not telat:
        kepala.append("HARI INI")
    if ke > 1:
        kepala.append(f"{'ULANG' if ulang else 'cetak'} ke-{ke}")
    out += [tebal(b) for b in bungkus(" | ".join(kepala))]

    out.append("-" * LEBAR)
    judul = k["judul"].upper()
    out += teks_besar(judul, "2x2" if len(judul) <= 16 else "1x2", tengah=False)
    out.append("-" * LEBAR)

    out += [tebal(b) for b in kv("Tempo" if telat else "Tgl", fmt_tgl_panjang(d), lb)]
    out += kv("Jam", k["jam"], lb)
    out += kv("Ulang", ulang_teks(k), lb)
    if kol(k, "proyek"):
        out += kv("Proyek", kol(k, "proyek"), lb)
    if kol(k, "nabung"):
        out += [tebal(b) for b in kv("Nabung", teks_nabung(k), lb)]
    if k["tgl_asal"] != k["tgl"]:
        out += kv("Asal", fmt_tgl(date.fromisoformat(k["tgl_asal"])), lb)

    isi = blok_isi(k["catatan"])
    if isi:
        out.append("-" * LEBAR)
        out += isi

    out.append("-" * LEBAR)
    out.append(f"{'SELESAI':<13}: {kid}")
    if kol(k, "nabung"):
        out.append(f"{'NOMINAL LAIN':<13}: {kid} <jml>")
    out.append(f"{'TUNDA +1hari':<13}: {kid}t")
    out.append(f"{'MUNDUR +1jam':<13}: {kid}m")
    out.append(f"{'BATAL':<13}: {kid}b")
    if k["tipe"] != "sekali":
        out.append(f"{'STOP SERI':<13}: {kid}x")
    out.append("=" * LEBAR)
    return out


def judul_bagian(teks, n=None):
    """Judul bagian di layar, mis. == TERLEWAT (2) =="""
    return f"== {teks}" + (f" ({n})" if n is not None else "") + " =="


def tampil_antrean(c):
    """h : yang perlu dikerjakan sekarang, dipisah TERLEWAT dan HARI INI (lengkap dengan isi)."""
    items = antrean(c)
    if not items:
        print("Tidak ada jadwal hari ini / terlewat.")
        return
    telat = [k for k in items if hari_telat(k)]
    kini = [k for k in items if not hari_telat(k)]
    for nama, rows in (("TERLEWAT", telat), ("HARI INI", kini)):
        if not rows:
            continue
        print(judul_bagian(nama, len(rows)))
        print(f"{'ID':>4}  {'TGL':<5} {'JAM':<5}  JUDUL")
        for k in rows:
            ket = []
            if hari_telat(k):
                ket.append(f"terlewat {hari_telat(k)} hari")
                if not waktunya_cetak(k):
                    ket.append(f"cetak {hari_ke_cetak_berikut(k)} hari lagi")
            if sudah_dicetak_hari_ini(k):
                ket.append("sudah dicetak")
            tambahan = f" ({', '.join(ket)})" if ket else ""
            print(f"{k['id']:>4}  {k['tgl'][8:10]}/{k['tgl'][5:7]} {k['jam']}  {label_judul(k)}{tambahan}")
            tampil_isi(k["catatan"], indent="        ")
    print("Cetak: c  |  Cetak ulang: cu  |  Selesai: ketik ID (mis. 12)")


def mendatang(c, dari, sampai):
    """Jadwal yang AKAN datang (tanggal dari..sampai): kejadian menunggu yang sudah ditunda ke
    tanggal itu + hasil hitungan aturan ulang jadwal aktif (belum punya ID)."""
    hasil = []
    for k in c.execute(
            """SELECT k.*, j.judul, j.catatan, j.proyek, j.nabung, j.setor FROM kejadian k JOIN jadwal j ON j.id=k.jadwal_id
               WHERE k.status='menunggu' AND k.tgl BETWEEN ? AND ?""",
            (dari.isoformat(), sampai.isoformat())).fetchall():
        hasil.append({"tgl": k["tgl"], "jam": k["jam"], "judul": label_judul(k), "catatan": k["catatan"],
                      "kid": k["id"], "jid": k["jadwal_id"], "ket": "ditunda"})
    for j in c.execute("SELECT * FROM jadwal WHERE aktif=1").fetchall():
        d = dari
        while d <= sampai:
            if cocok(j, d) and not c.execute(
                    "SELECT 1 FROM kejadian WHERE jadwal_id=? AND tgl_asal=?",
                    (j["id"], d.isoformat())).fetchone():
                hasil.append({"tgl": d.isoformat(), "jam": j["jam"], "judul": label_judul(j),
                              "catatan": j["catatan"], "kid": None, "jid": j["id"], "ket": ""})
            d += timedelta(days=1)
    return sorted(hasil, key=lambda r: (r["tgl"], r["jam"], r["jid"]))


def baris_agenda(kid, tgl, jam, judul, ket="", catatan="", dengan_tgl=True):
    """Satu baris agenda: ID  Hari dd/mm  jam  judul [total] (ket)"""
    d = tgl if isinstance(tgl, date) else date.fromisoformat(tgl)
    idt = str(kid) if kid else "-"
    if dengan_tgl:
        teks = f"{idt:>4} {HARI[d.weekday()]} {d:%d/%m} {jam} {judul}"
    else:
        teks = f"{idt:>4} {jam} {judul}"
    total, n = hitung_nominal(catatan)
    if n:
        teks += f" [{rupiah(total)}]"
    if ket:
        teks += f" ({ket})"
    return teks


def agenda(c):
    """d : agenda berkelompok TERLEWAT | HARI INI | BESOK | MINGGU DEPAN."""
    hi = hari_ini()
    besok = hi + timedelta(days=1)
    ujung = hi + timedelta(days=JANGKAUAN_AGENDA)
    items = antrean(c)
    telat = [k for k in items if hari_telat(k)]
    kini = [k for k in items if not hari_telat(k)]
    depan = mendatang(c, besok, ujung)
    r_besok = [r for r in depan if r["tgl"] == besok.isoformat()]
    r_pekan = [r for r in depan if r["tgl"] > besok.isoformat()]

    def baris_k(k):
        ket = []
        if hari_telat(k):
            ket.append(f"telat {hari_telat(k)} hari")
        if k["tgl_asal"] != k["tgl"]:
            ket.append("ditunda")
        if sudah_dicetak_hari_ini(k):
            ket.append("tercetak")
        return baris_agenda(k["id"], k["tgl"], k["jam"], label_judul(k), ", ".join(ket), k["catatan"])

    print(f"AGENDA | {fmt_tgl_panjang(hi)}")

    print(judul_bagian("TERLEWAT", len(telat)))
    for k in telat:
        print(baris_k(k))
    if not telat:
        print("   (kosong)")

    print(judul_bagian("HARI INI", len(kini)))
    for k in kini:
        print(baris_k(k))
    if not kini:
        print("   (kosong)")

    print(judul_bagian("BESOK", len(r_besok)))
    for r in r_besok:
        print(baris_agenda(r["kid"], r["tgl"], r["jam"], r["judul"], r["ket"], r["catatan"]))
    if not r_besok:
        print("   (kosong)")

    print(judul_bagian(f"MINGGU DEPAN s/d {ujung:%d/%m}", len(r_pekan)))
    tgl_lalu = None
    for r in r_pekan:
        if r["tgl"] != tgl_lalu:
            tgl_lalu = r["tgl"]
            d = date.fromisoformat(tgl_lalu)
            print(f" {HARI_PANJANG[d.weekday()]} {d:%d/%m}")
        print(baris_agenda(r["kid"], r["tgl"], r["jam"], r["judul"], r["ket"], r["catatan"],
                           dengan_tgl=False))
    if not r_pekan:
        print("   (kosong)")

    ber = c.execute("SELECT COUNT(*) FROM jadwal WHERE aktif=1 AND tipe!='sekali'").fetchone()[0]
    print(f"\nBerulang aktif: {ber} -> ketik r")
    print("Rinci: h | Selesai: e | Daur ulang: y")
    print("ID '-' = baru dapat ID pada harinya.")


URUTAN_KATEGORI = ["HARIAN", "MINGGUAN", "TIAP N HARI", "BULANAN", "TAHUNAN", "LAINNYA"]


def kategori_ulang(j):
    t = j["tipe"]
    if t == "harian":
        return "HARIAN"
    if t == "mingguan":
        return "MINGGUAN"
    if t == "interval":
        return "MINGGUAN" if int(j["param"] or 1) % 7 == 0 else "TIAP N HARI"
    if t in ("bulanan", "nbulan"):
        return "BULANAN"
    if t == "tahunan":
        return "TAHUNAN"
    return "LAINNYA"


def berikutnya(j):
    """Tanggal kemunculan berikutnya (setelah hari ini), atau None."""
    batas = 366 * max(1, int(j["param"] or 1)) + 1 if j["tipe"] == "tahunan" else 400
    d = hari_ini() + timedelta(days=1)
    for _ in range(batas):
        if j["akhir"] and d > date.fromisoformat(j["akhir"]):
            return None
        if cocok(j, d):
            return d
        d += timedelta(days=1)
    return None


def berulang(c):
    """r : semua jadwal berulang yang aktif, dikelompokkan per jenis pengulangan."""
    js = c.execute("SELECT * FROM jadwal WHERE aktif=1 AND tipe!='sekali' ORDER BY jam, id").fetchall()
    if not js:
        print("Belum ada jadwal berulang yang aktif. Tambah: t")
        return
    print(f"JADWAL BERULANG ({len(js)} aktif)")
    for nama in URUTAN_KATEGORI:
        rows = [j for j in js if kategori_ulang(j) == nama]
        if not rows:
            continue
        print(judul_bagian(nama, len(rows)))
        for j in rows:
            nx = berikutnya(j)
            sampai = f" s/d {fmt_tgl(date.fromisoformat(j['akhir']))}" if j["akhir"] else ""
            print(f"#{j['id']:<3} {label_judul(j)}")
            print(f"     {j['jam']} | {ulang_teks(j)}{sampai}")
            print(f"     berikut: {fmt_tgl(nx) if nx else '-'}")
    print("Ubah: u <no> | Stop: s <no> | Rinci: l <no>")


def cetak_antrean(c, hanya=None):
    if hanya:
        k = c.execute(
            """SELECT k.*, j.judul, j.catatan, j.tipe, j.param, j.proyek, j.nabung, j.setor
               FROM kejadian k JOIN jadwal j ON j.id=k.jadwal_id
               WHERE k.id=? AND k.status='menunggu'""", (hanya,)).fetchone()
        semua = [k] if k else []
    else:
        semua = antrean(c)
    if not semua:
        print("Tidak ada jadwal yang perlu dicetak.")
        return

    # satu jadwal hanya boleh dicetak 1x per hari (besok boleh lagi jika belum selesai)
    items = [k for k in semua if not sudah_dicetak_hari_ini(k)]
    ditahan = [str(k["id"]) for k in semua if sudah_dicetak_hari_ini(k)]
    if ditahan:
        print("Tidak dicetak ulang (sudah dicetak hari ini): ID " + ", ".join(ditahan))
        print(f"Jika belum selesai, tercetak lagi saat terlewat {KELIPATAN_TERLEWAT} hari.")
    if not items:
        return

    # terlewat hanya ikut cetak saat terlewat kelipatan 4 hari (4, 8, 12, ...);
    # cetak satu ID langsung (c 12) tidak kena aturan ini
    if not hanya:
        belum = [k for k in items if not waktunya_cetak(k)]
        if belum:
            print(f"Terlewat, belum waktunya cetak (tiap kelipatan {KELIPATAN_TERLEWAT} hari): "
                  + ", ".join(f"ID {k['id']} ({hari_telat(k)} hr)" for k in belum))
        items = [k for k in items if waktunya_cetak(k)]
        if not items:
            print("Tidak ada jadwal yang perlu dicetak sekarang.")
            return

    # satu pekerjaan cetak per jadwal (tanpa header hari/tanggal)
    jobs = ["\n".join(teks_item(k)) for k in items]
    n = cetak_bertahap(jobs)
    tgl = hari_ini().isoformat()
    for k in items[:n]:
        telat = hari_telat(k)
        det = f"cetak ke-{(k['dicetak'] or 0) + 1}" + (f", terlewat {telat} hari" if telat else "")
        catat(c, k["jadwal_id"], k["id"], "dicetak", det)
        c.execute("UPDATE kejadian SET dicetak=dicetak+1, dicetak_tgl=? WHERE id=?", (tgl, k["id"]))
    c.commit()
    print(f"{n} dari {len(items)} jadwal dikirim ke RawBT.")


def cetak_ulang(c, arg):
    """cu [ID] : cetak ulang satu jadwal yang masih menunggu (di luar aturan 1x per hari)."""
    if arg and arg[0].isdigit():
        kid = int(arg[0])
    else:
        pernah = [k for k in antrean(c) if (k["dicetak"] or 0) > 0]
        if not pernah:
            print("Belum ada jadwal menunggu yang pernah dicetak. Pakai: c")
            return
        print(judul_bagian("SUDAH PERNAH DICETAK", len(pernah)))
        for k in pernah:
            tg = k["dicetak_tgl"] or "????-??-??"
            print(f"{k['id']:>4}  {k['judul']} (dicetak {k['dicetak']}x, terakhir {tg[8:10]}/{tg[5:7]})")
        s = tanya("ID yang dicetak ulang (Enter = batal)")
        if not s.isdigit():
            print("Dibatalkan.")
            return
        kid = int(s)
    k = c.execute(
        """SELECT k.*, j.judul, j.catatan, j.tipe, j.param, j.proyek, j.nabung, j.setor
           FROM kejadian k JOIN jadwal j ON j.id=k.jadwal_id
           WHERE k.id=? AND k.status='menunggu'""", (kid,)).fetchone()
    if not k:
        print(f"ID {kid} tidak ditemukan atau sudah tidak menunggu.")
        return
    if cetak_bertahap(["\n".join(teks_item(k, ulang=True))]):
        ke = (k["dicetak"] or 0) + 1
        catat(c, k["jadwal_id"], kid, "dicetak", f"cetak ulang ke-{ke}")
        c.execute("UPDATE kejadian SET dicetak=dicetak+1, dicetak_tgl=? WHERE id=?",
                  (hari_ini().isoformat(), kid))
        c.commit()
        print(f"ID {kid} dicetak ulang (ke-{ke}).")


# --------------------------------------------------------------- aksi ID
def hentikan(c, jid, alasan=""):
    for k in c.execute("SELECT id FROM kejadian WHERE jadwal_id=? AND status='menunggu'", (jid,)).fetchall():
        c.execute("UPDATE kejadian SET status='batal', ditutup=? WHERE id=?", (sekarang(), k["id"]))
        catat(c, jid, k["id"], "batal", "seri dihentikan")
    c.execute("UPDATE jadwal SET aktif=0 WHERE id=?", (jid,))
    catat(c, jid, None, "berhenti", alasan)


def proses(c, kata):
    m = KODE.match(kata[0])
    kid, aksi = int(m.group(1)), m.group(2).lower()
    k = c.execute(
        "SELECT k.*, j.judul, j.tipe, j.proyek, j.nabung, j.setor FROM kejadian k JOIN jadwal j ON j.id=k.jadwal_id WHERE k.id=?",
        (kid,)).fetchone()
    if not k:
        print(f"ID {kid} tidak ditemukan.")
        return
    if k["status"] != "menunggu":
        print(f"ID {kid} sudah berstatus {k['status'].upper()}.")
        return

    jid, judul = k["jadwal_id"], k["judul"]
    sisa = kata[1:]
    hi = hari_ini()
    nowdt = datetime.now()

    if aksi == "":                                   # SELESAI
        nabung, setor = kol(k, "nabung"), 0
        if nabung:
            n = baca_nominal(sisa[0]) if sisa else None
            if n and n >= 100:                       # 12 25rb = nominal lain hari ini
                setor = n
                sisa = sisa[1:]
            else:
                setor = kol(k, "setor", 0)
            if setor <= 0:
                print(f"ID {kid} jadwal nabung '{nabung}' belum ada nominalnya.")
                print(f"Ketik dengan nominal: {kid} 20rb  (atau {kid} 50.000)")
                return
        telat = (hi - date.fromisoformat(k["tgl"])).days
        det = f"telat {telat} hari" if telat > 0 else "tepat waktu"
        if setor:
            det += f" | setor {rupiah(setor)}"
        if sisa:
            det += " | " + " ".join(sisa)
        c.execute("UPDATE kejadian SET status='selesai', ditutup=? WHERE id=?", (sekarang(), kid))
        catat(c, jid, kid, "selesai", det)
        print(f"SELESAI  ID {kid}: {judul} ({det})")
        if setor:
            tabung(c, nabung, setor, jid, kid, " ".join(sisa) or judul, kol(k, "proyek"))
            print(f"TABUNGAN {nabung}: +{rupiah(setor)} -> saldo {rp_saldo(saldo_tabungan(c, nabung))}")
        if kol(k, "proyek"):
            print(ringkas_proyek(c, kol(k, "proyek")))

    elif aksi == "t":                                # TUNDA (hari)
        n = 1
        if sisa and sisa[0].isdigit():
            n = max(1, int(sisa.pop(0)))
        baru = hi + timedelta(days=n)
        det = f"{k['tgl']} -> {baru.isoformat()} (+{n} hari)"
        if sisa:
            det += " | " + " ".join(sisa)
        c.execute("UPDATE kejadian SET tgl=? WHERE id=?", (baru.isoformat(), kid))
        catat(c, jid, kid, "tunda", det)
        print(f"DITUNDA  ID {kid}: {judul} -> {fmt_tgl(baru)}")

    elif aksi == "m":                                # MUNDUR (jam)
        if sisa and re.match(r"^\d{1,2}:\d{2}$", sisa[0]):
            jm = baca_jam(sisa.pop(0))
            if not jm:
                print("Jam tidak valid.")
                return
            h, mn = map(int, jm.split(":"))
            target = nowdt.replace(hour=h, minute=mn, second=0, microsecond=0)
            if target <= nowdt:
                target += timedelta(days=1)
        else:
            jam_n = 1.0
            if sisa and re.match(r"^\d+([.,]\d+)?$", sisa[0]):
                jam_n = float(sisa.pop(0).replace(",", "."))
            if jam_n <= 0:
                jam_n = 1.0
            target = nowdt + timedelta(hours=jam_n)
        det = f"{k['tgl']} {k['jam']} -> {target:%Y-%m-%d %H:%M}"
        if sisa:
            det += " | " + " ".join(sisa)
        c.execute("UPDATE kejadian SET tgl=?, jam=? WHERE id=?",
                  (target.date().isoformat(), f"{target:%H:%M}", kid))
        catat(c, jid, kid, "mundur", det)
        print(f"DIUNDUR  ID {kid}: {judul} -> {fmt_tgl(target.date())} {target:%H:%M}")

    elif aksi == "b":                                # BATAL (kejadian ini saja)
        det = " ".join(sisa)
        c.execute("UPDATE kejadian SET status='batal', ditutup=? WHERE id=?", (sekarang(), kid))
        catat(c, jid, kid, "batal", det)
        print(f"BATAL    ID {kid}: {judul}")

    elif aksi == "x":                                # STOP seluruh seri
        hentikan(c, jid, f"dari ID {kid} " + " ".join(sisa))
        print(f"SERI DIHENTIKAN: {judul} (jadwal #{jid})")

    c.commit()


# -------------------------------------------------------------- jadwal
def pilih_id(c, arg, tujuan):
    """Ambil nomor jadwal dari argumen; kalau kosong tampilkan daftar lalu tanya."""
    if arg and arg[0].isdigit():
        return int(arg[0])
    if not c.execute("SELECT 1 FROM jadwal").fetchone():
        print("Belum ada jadwal. Ketik: t")
        return None
    daftar(c)
    s = tanya(f"Nomor jadwal yang mau {tujuan} (Enter = batal)")
    if s.isdigit():
        return int(s)
    print("Dibatalkan.")
    return None


def tanya_ulang(mulai, boleh_kosong=False):
    """Tanya pola pengulangan -> (tipe, param). Kosong & boleh_kosong -> None (tidak diubah)."""
    print("Pengulangan:")
    print(" 1 sekali    2 harian    3 mingguan")
    print(" 4 bulanan   5 tahunan   6 tiap N hari")
    print(" atau kode: h7, M2, b1, t1, sen,rab")
    label = "Pilih (Enter = tidak diubah)" if boleh_kosong else "Pilih"
    while True:
        s = tanya(label, "" if boleh_kosong else "1")
        if not s:
            return None
        tipe = {"1": "sekali", "2": "harian", "3": "mingguan", "4": "bulanan",
                "5": "tahunan", "6": "interval"}.get(s)
        if not tipe:
            u = baca_ulang(s, mulai)
            if u:
                return u
            print("Tidak dikenal. Pilih 1-6 atau kode seperti h7, M2, b1, sen,rab.")
            continue
        param = ""
        if tipe == "mingguan":
            while True:
                hh = baca_hari(tanya("Hari (mis. 1,3,5 atau senin,rabu; 1=Senin)",
                                     str(mulai.weekday() + 1)))
                if hh:
                    break
                print("Hari tidak dikenali.")
            param = ",".join(map(str, hh))
        elif tipe == "bulanan":
            tg = tanya("Tanggal tiap bulan (1-31)", str(mulai.day))
            param = tg if tg.isdigit() and 1 <= int(tg) <= 31 else str(mulai.day)
        elif tipe == "interval":
            n = tanya("Tiap berapa hari", "2")
            param = n if n.isdigit() and int(n) >= 1 else "2"
        return tipe, param


def terapkan_aturan_baru(c, jid):
    """Setelah mulai/ulang/akhir berubah: kejadian menunggu yang tidak cocok lagi dibatalkan,
    lalu jadwal dihitung ulang mulai hari ini (tanggal yang sudah punya kejadian tidak digandakan)."""
    j = c.execute("SELECT * FROM jadwal WHERE id=?", (jid,)).fetchone()
    for k in c.execute("SELECT * FROM kejadian WHERE jadwal_id=? AND status='menunggu'", (jid,)).fetchall():
        if not cocok(j, date.fromisoformat(k["tgl_asal"])):
            c.execute("UPDATE kejadian SET status='batal', ditutup=? WHERE id=?", (sekarang(), k["id"]))
            catat(c, jid, k["id"], "batal", "tidak cocok dengan aturan baru")
    hi = hari_ini()
    if j["tipe"] == "sekali" and date.fromisoformat(j["mulai"]) <= hi:
        awal = None                                     # tanggal sekali ini sudah lewat/hari ini
    else:
        awal = (hi - timedelta(days=1)).isoformat()     # seri berulang: lanjut dari hari ini
    c.execute("UPDATE jadwal SET terakhir=? WHERE id=?", (awal, jid))
    c.commit()
    sinkron(c)


def ubah(c, arg):
    """Edit judul, jam, mulai, pengulangan, akhir, isi, atau aktifkan lagi sebuah jadwal."""
    jid = pilih_id(c, arg, "diubah")
    if jid is None:
        return
    while True:
        j = c.execute("SELECT * FROM jadwal WHERE id=?", (jid,)).fetchone()
        if not j:
            print("Jadwal tidak ditemukan.")
            return
        isi = (j["catatan"] or "").strip()
        if isi:
            tot, n = hitung_nominal(isi)
            ket_isi = f"{len(isi.splitlines())} baris" + (f", TOTAL {rupiah(tot)}" if n else "")
        else:
            ket_isi = "(kosong)"
        print(f"\n#{jid}  [{'AKTIF' if j['aktif'] else 'BERHENTI'}]")
        print(f" 1 Judul : {j['judul']}")
        print(f" 2 Jam   : {j['jam']}")
        print(f" 3 Mulai : {fmt_tgl(date.fromisoformat(j['mulai']))}")
        print(f" 4 Ulang : {ulang_teks(j)}")
        print(f" 5 Akhir : {fmt_tgl(date.fromisoformat(j['akhir'])) if j['akhir'] else '-'}")
        print(f" 6 Isi   : {ket_isi}")
        print(f" 7 Proyek: {kol(j, 'proyek') or '-'}")
        print(f" 8 Nabung: {teks_nabung(j)}")
        if not j["aktif"]:
            print(" 9 Aktifkan lagi")
        pil = tanya("Nomor yang diubah (Enter = selesai)")
        if not pil:
            return
        aturan = False

        if pil == "1":
            baru = tanya("Judul baru (Enter = tidak diubah)")
            if baru:
                c.execute("UPDATE jadwal SET judul=? WHERE id=?", (baru, jid))
                catat(c, jid, None, "ubah", f"judul: {j['judul']} -> {baru}")
                c.commit()
                print("Judul diubah.")

        elif pil == "2":
            s = tanya("Jam baru HH:MM (Enter = tidak diubah)")
            if s:
                jam = baca_jam(s)
                if not jam:
                    print("Format jam salah. Contoh: 07:30")
                    continue
                # kejadian menunggu yang belum digeser ikut jam baru
                c.execute("UPDATE kejadian SET jam=? WHERE jadwal_id=? AND status='menunggu' "
                          "AND jam=? AND tgl=tgl_asal", (jam, jid, j["jam"]))
                c.execute("UPDATE jadwal SET jam=? WHERE id=?", (jam, jid))
                catat(c, jid, None, "ubah", f"jam: {j['jam']} -> {jam}")
                c.commit()
                print("Jam diubah.")

        elif pil == "3":
            s = tanya("Tanggal mulai baru (h, b, +N, 10/3/26; Enter = tidak diubah)")
            if s:
                mulai = baca_tgl(s)
                if not mulai:
                    print("Format tanggal salah.")
                    continue
                if j["akhir"] and mulai > date.fromisoformat(j["akhir"]):
                    print("Tanggal mulai tidak boleh setelah tanggal akhir.")
                    continue
                c.execute("UPDATE jadwal SET mulai=? WHERE id=?", (mulai.isoformat(), jid))
                catat(c, jid, None, "ubah", f"mulai: {j['mulai']} -> {mulai.isoformat()}")
                c.commit()
                aturan = True
                print("Tanggal mulai diubah.")

        elif pil == "4":
            hasil = tanya_ulang(date.fromisoformat(j["mulai"]), boleh_kosong=True)
            if hasil:
                tipe, param = hasil
                akhir = None if tipe == "sekali" else j["akhir"]
                c.execute("UPDATE jadwal SET tipe=?, param=?, akhir=? WHERE id=?",
                          (tipe, param, akhir, jid))
                catat(c, jid, None, "ubah", f"ulang: {ulang_teks(j)} -> {ulang_teks({'tipe': tipe, 'param': param})}")
                c.commit()
                aturan = True
                print("Pengulangan diubah.")

        elif pil == "5":
            if j["tipe"] == "sekali":
                print("Jadwal sekali tidak punya tanggal akhir.")
                continue
            s = tanya("Tanggal akhir baru (Enter = tidak diubah, - = tanpa akhir)")
            if s:
                if s == "-":
                    akhir = None
                else:
                    akhir = baca_tgl(s)
                    if not akhir:
                        print("Format tanggal salah. Contoh: 10/3/27")
                        continue
                    if akhir < date.fromisoformat(j["mulai"]):
                        print("Tanggal akhir lebih awal dari tanggal mulai.")
                        continue
                c.execute("UPDATE jadwal SET akhir=? WHERE id=?",
                          (akhir.isoformat() if akhir else None, jid))
                catat(c, jid, None, "ubah", f"akhir: {j['akhir'] or '-'} -> {akhir.isoformat() if akhir else '-'}")
                c.commit()
                aturan = True
                print("Tanggal akhir diubah.")

        elif pil == "6":
            ubah_isi(c, [str(jid)])

        elif pil == "7":
            lama = kol(j, "proyek")
            baru = tanya_proyek(c, lama)
            if baru != lama:
                c.execute("UPDATE jadwal SET proyek=? WHERE id=?", (baru, jid))
                catat(c, jid, None, "ubah", f"proyek: {lama or '-'} -> {baru or '-'}")
                c.commit()
                print(f"Proyek: {baru or TANPA_PROYEK}")

        elif pil == "8":
            lama = (kol(j, "nabung"), kol(j, "setor", 0))
            baru = tanya_nabung(c, *lama)
            if baru != lama:
                ket_baru = teks_nabung({"nabung": baru[0], "setor": baru[1]})
                c.execute("UPDATE jadwal SET nabung=?, setor=? WHERE id=?", (baru[0], baru[1], jid))
                catat(c, jid, None, "ubah", f"nabung: {teks_nabung(j)} -> {ket_baru}")
                c.commit()
                print(f"Nabung: {ket_baru}")

        elif pil == "9" and not j["aktif"]:
            c.execute("UPDATE jadwal SET aktif=1 WHERE id=?", (jid,))
            catat(c, jid, None, "aktif", "diaktifkan lagi")
            c.commit()
            aturan = True
            print("Jadwal aktif lagi.")

        else:
            print("Pilih nomor yang ada di daftar.")

        if aturan:
            if not j["aktif"] and pil != "9":
                print("(Jadwal masih BERHENTI. Pilih 9 untuk mengaktifkannya lagi.)")
            terapkan_aturan_baru(c, jid)
            if antrean(c):
                print("Ada jadwal jatuh tempo. Ketik: c (cetak)")


def tambah(c):
    print("-- Jadwal baru (judul kosong = batal) --")
    judul = tanya("Judul")
    if not judul:
        print("Dibatalkan.")
        return
    print("Isi / catatan (boleh kosong).")
    print("Enter = baris baru, baris kosong = selesai.")
    print("Nominal (15.000, Rp5000, 15rb, 1,5jt) dijumlah otomatis.")
    catatan = baca_isi()
    while True:
        jam = baca_jam(tanya("Jam (HH:MM)", "08:00"))
        if jam:
            break
        print("Format jam salah.")
    while True:
        mulai = baca_tgl(tanya("Tanggal (h=hari ini, b=besok, +N/-N hari, YYYY-MM-DD)", "h"), hari_ini())
        if mulai:
            break
        print("Format tanggal salah.")
    tipe, param = tanya_ulang(mulai)
    akhir = None
    if tipe != "sekali":
        a = tanya("Berakhir tanggal (kosong = tanpa akhir)")
        if a:
            akhir = baca_tgl(a)
            if akhir is None:
                print("Format salah, dianggap tanpa akhir.")
    proyek = tanya_proyek(c)
    nabung, setor = tanya_nabung(c)
    simpan_jadwal(c, judul, catatan, jam, mulai, tipe, param, akhir,
                  proyek=proyek, nabung=nabung, setor=setor)


def simpan_jadwal(c, judul, catatan, jam, mulai, tipe, param, akhir, diam=False,
                  proyek="", nabung="", setor=0):
    cur = c.execute(
        "INSERT INTO jadwal(judul,catatan,jam,tipe,param,mulai,akhir,dibuat,proyek,nabung,setor) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (judul, catatan, jam, tipe, param, mulai.isoformat(),
         akhir.isoformat() if akhir else None, sekarang(), proyek or "", nabung or "", int(setor or 0)))
    jid = cur.lastrowid
    info = ulang_teks({"tipe": tipe, "param": param})
    catat(c, jid, None, "dibuat", info)
    c.commit()
    sinkron(c)
    if diam:
        return jid
    ket = f"Jadwal #{jid}: {judul} | mulai {fmt_tgl(mulai)} {jam} | {info}"
    if akhir:
        ket += f" | sampai {fmt_tgl(akhir)}"
    if proyek:
        ket += f" | proyek {proyek}"
    if nabung:
        ket += f" | nabung {teks_nabung({'nabung': nabung, 'setor': setor})}"
    print(ket)
    tampil_isi(catatan)
    if antrean(c):
        print("Ada jadwal jatuh tempo. Ketik: c (cetak)")
    return jid


def ubah_isi(c, arg):
    """Lihat / ganti / tambah / kosongkan isi sebuah jadwal."""
    jid = pilih_id(c, arg, "dilihat/diubah isinya")
    if jid is None:
        return
    j = c.execute("SELECT * FROM jadwal WHERE id=?", (jid,)).fetchone()
    if not j:
        print("Jadwal tidak ditemukan.")
        return
    print(f"#{j['id']} {j['judul']}")
    lama = (j["catatan"] or "").strip()
    if lama:
        print("Isi sekarang:")
        tampil_isi(lama)
        pil = tanya("1 ganti semua | 2 tambah di bawah | 3 kosongkan | Enter batal")
    else:
        print("Isi masih kosong.")
        pil = "1"

    if pil == "3":
        baru, mode = "", "kosongkan"
    elif pil in ("1", "2"):
        print("Ketik isi. Enter = baris baru, baris kosong = selesai.")
        tambahan = baca_isi()
        if not tambahan:
            print("Tidak ada isi baru, tidak diubah.")
            return
        if pil == "2":
            baru, mode = lama + "\n" + tambahan, "tambah"
        else:
            baru, mode = tambahan, "ganti"
    else:
        print("Dibatalkan.")
        return

    c.execute("UPDATE jadwal SET catatan=? WHERE id=?", (baru, jid))
    catat(c, jid, None, "isi", mode)
    c.commit()
    if baru:
        print("Isi diperbarui:")
        tampil_isi(baru)
    else:
        print("Isi dikosongkan.")


# ---- tambah cepat: Judul#isi#mulai#ulang#sampai#jam
FORMAT_CEPAT = "Judul#isi#mulai#ulang#sampai#jam#proyek#nabung   (setelah judul boleh dikosongkan)"


def baca_ulang(s, mulai):
    """Kode pengulangan -> (tipe, param); None kalau tidak dikenal. Kosong = sekali."""
    s = s.strip().lower()
    if not s:
        return ("sekali", "")
    m = re.match(r"^([hmbt])(\d+)$", s)
    if m:
        k, n = m.group(1), int(m.group(2))
        if n < 1:
            return None
        if k == "h":
            return ("harian", "") if n == 1 else ("interval", str(n))
        if k == "m":
            return ("interval", str(7 * n))
        if k == "b":
            return ("nbulan", f"{n},{mulai.day}")
        return ("tahunan", str(n) if n > 1 else "")
    if re.search(r"[a-z]", s):
        hh = baca_hari(s)
        if hh:
            return ("mingguan", ",".join(map(str, hh)))
    return None


def tambah_cepat(c, teks, diam=False, dobel=False):
    f = [x.strip() for x in teks.split("#")]
    if len(f) > 8:
        print(f"Kebanyakan tanda # ({len(f) - 1}, maks 7). Format: {FORMAT_CEPAT}")
        return
    f = (f + [""] * 8)[:8]
    judul, catatan, f_mulai, f_ulang, f_akhir, f_jam, f_proyek, f_nabung = f
    judul, t_proyek, t_nabung = ambil_tag(judul)
    f_proyek = (f_proyek or t_proyek).replace("_", " ")
    f_nabung = (f_nabung or t_nabung).replace("_", " ")
    if not judul and f_nabung:                       # '$Andri:20rb##h0#h1' -> judul 'Nabung Andri'
        judul = "Nabung " + re.split(r"\s*[:=]\s*|\s+", f_nabung)[0]
    if not judul:
        print("Judul kosong. Format:", FORMAT_CEPAT)
        return
    # di isi, tanda ; (atau \n) = pindah baris
    catatan = "\n".join(p.strip() for p in re.split(r";|\\n", catatan) if p.strip())
    mulai = baca_tgl(f_mulai or "h0")
    if not mulai:
        print(f"Mulai '{f_mulai}' tidak dikenal. Pakai h0 (hari ini), h1 (besok), atau tanggal 10/3/26.")
        return
    ulang = baca_ulang(f_ulang, mulai)
    if not ulang:
        print(f"Ulang '{f_ulang}' tidak dikenal. Pakai h7 / M2 / b1 / t1, atau nama hari (sen,rab).")
        return
    tipe, param = ulang
    akhir = None
    if f_akhir and tipe != "sekali":
        akhir = baca_tgl(f_akhir)
        if not akhir:
            print(f"Tanggal akhir '{f_akhir}' tidak dikenal. Contoh: 10/3/27")
            return
        if akhir < mulai:
            print("Tanggal akhir lebih awal dari tanggal mulai.")
            return
    jam = JAM_BAWAAN
    if f_jam:
        jam = baca_jam(f_jam)
        if not jam:
            print("Jam tidak valid. Contoh: 07:30")
            return
    proyek = pilih_nama(c, "proyek", f_proyek) if f_proyek else ""
    nabung, setor = "", 0
    if f_nabung:
        nb = baca_nabung(f_nabung)
        if not nb:
            print(f"Nabung '{f_nabung}' tidak dikenal. Contoh: Andri:20rb")
            return
        nabung, setor = pilih_nama(c, "tabungan", nb[0]), nb[1]
    if dobel and c.execute(
            "SELECT 1 FROM jadwal WHERE judul=? AND catatan=? AND mulai=? AND tipe=? AND param=?",
            (judul, catatan, mulai.isoformat(), tipe, param)).fetchone():
        return "dobel"
    return simpan_jadwal(c, judul, catatan, jam, mulai, tipe, param, akhir, diam=diam,
                         proyek=proyek, nabung=nabung, setor=setor)


def hapus(c, arg):
    jid = pilih_id(c, arg, "dihapus TOTAL")
    if jid is None:
        return
    j = c.execute("SELECT * FROM jadwal WHERE id=?", (jid,)).fetchone()
    if not j:
        print("Jadwal tidak ditemukan.")
        return
    jwb = input(f"Hapus jadwal #{j['id']} '{j['judul']}' beserta SEMUA riwayatnya? (y/n): ")
    if jwb.strip().lower() != "y":
        print("Dibatalkan.")
        return
    for tabel in ("log", "kejadian"):
        c.execute(f"DELETE FROM {tabel} WHERE jadwal_id=?", (j["id"],))
    c.execute("DELETE FROM jadwal WHERE id=?", (j["id"],))
    c.commit()
    print("Dihapus.")


def kelompok(c):
    """Bagi semua jadwal: (berulang aktif, sekali menunggu, selesai/berhenti)."""
    js = c.execute("SELECT * FROM jadwal ORDER BY id").fetchall()
    return ([j for j in js if j["aktif"] and j["tipe"] != "sekali"],
            [j for j in js if j["aktif"] and j["tipe"] == "sekali"],
            [j for j in js if not j["aktif"]])


def daftar(c):
    ber, sek, tun = kelompok(c)
    if not (ber or sek or tun):
        print("Belum ada jadwal. Ketik: t")
        return
    for nama, rows in (("BERULANG", ber), ("SEKALI", sek), ("SELESAI / BERHENTI", tun)):
        if rows:
            print(judul_bagian(nama, len(rows)))
            for j in rows:
                print(f"#{j['id']:<3} {j['jam']} {label_judul(j)} | {ulang_teks(j)}")


def stop(c, arg):
    jid = pilih_id(c, arg, "dihentikan")
    if jid is None:
        return
    j = c.execute("SELECT * FROM jadwal WHERE id=?", (jid,)).fetchone()
    if not j:
        print("Jadwal tidak ditemukan.")
        return
    hentikan(c, j["id"], "dihentikan manual")
    c.commit()
    print(f"Jadwal #{j['id']} ({j['judul']}) dihentikan. Riwayat tetap tersimpan.")


# ------------------------------------------------- laporan selesai & daur ulang
def tgl_pendek(t):
    """'2026-11-24...' -> '24/11' (kosong jika tidak ada)."""
    return f"{t[8:10]}/{t[5:7]}" if t and len(t) >= 10 else ""


def alasan_tuntas(c, j):
    """Kenapa jadwal ini sudah tidak aktif -> (alasan, tanggal)."""
    last = c.execute(
        "SELECT aksi, waktu FROM log WHERE jadwal_id=? AND aksi IN ('selesai','berhenti','batal') "
        "ORDER BY id DESC LIMIT 1", (j["id"],)).fetchone()
    if last and last["aksi"] == "berhenti":
        return "dihentikan", last["waktu"][:10]
    if j["tipe"] == "sekali":
        if last and last["aksi"] == "batal":
            return "dibatalkan", last["waktu"][:10]
        return "selesai", (last["waktu"][:10] if last else "")
    return "masa berlaku habis", j["akhir"] or ""


def laporan_selesai(c, arg):
    """e [N] : jadwal yang sudah selesai/berhenti + N kejadian selesai terakhir (bawaan 15)."""
    batas = int(arg[0]) if arg and arg[0].isdigit() else 15
    ber, sek, tun = kelompok(c)

    print(judul_bagian("JADWAL SELESAI / BERHENTI", len(tun)))
    if not tun:
        print("   (belum ada)")
    for j in tun:
        st = hitung(c, j["id"])
        alasan, tg = alasan_tuntas(c, j)
        print(f"#{j['id']:<3} {label_judul(j)}")
        print(f"     {ulang_teks(j)} | {alasan} {tgl_pendek(tg)} | OK {st['selesai']}x".replace("  |", " |"))

    total = c.execute("SELECT COUNT(*) FROM kejadian WHERE status='selesai'").fetchone()[0]
    rows = c.execute(
        """SELECT k.id, k.jadwal_id, k.ditutup, j.judul,
                  (SELECT detail FROM log WHERE kejadian_id=k.id AND aksi='selesai'
                   ORDER BY id DESC LIMIT 1) AS det
           FROM kejadian k JOIN jadwal j ON j.id=k.jadwal_id
           WHERE k.status='selesai' ORDER BY k.ditutup DESC, k.id DESC LIMIT ?""", (batas,)).fetchall()
    print(judul_bagian(f"SELESAI TERAKHIR ({len(rows)} dari {total})"))
    if rows:
        print(f"{'ID':>4}  {'JDW':<4} {'TGL':<5}  JUDUL")
    else:
        print("   (belum ada)")
    for k in rows:
        det = f" ({k['det']})" if k["det"] else ""
        print(f"{k['id']:>4}  #{k['jadwal_id']:<3} {tgl_pendek(k['ditutup'] or ''):<5}  {k['judul']}{det}")
    print("Daur ulang: y <no jadwal>  (mis. y 7 b = mulai besok)")
    if total > len(rows):
        print(f"Lebih banyak: e {max(50, batas * 2)}")


def daur_ulang(c, arg):
    """y [no] [tanggal] : buat jadwal BARU dari salinan jadwal lama (riwayat lama tetap)."""
    cepat = None
    if arg and arg[0].isdigit():
        jid = int(arg[0])
        if len(arg) > 1:
            cepat = baca_tgl(arg[1])
            if not cepat:
                print(f"Tanggal '{arg[1]}' tidak dikenal. Contoh: h, b, +3, 10/3/26")
                return
    else:
        ber, sek, tun = kelompok(c)
        if not tun:
            print("Belum ada jadwal selesai/berhenti. (y <no> boleh dipakai untuk jadwal mana saja)")
            return
        print(judul_bagian("SELESAI / BERHENTI", len(tun)))
        for j in tun:
            print(f"#{j['id']:<3} {j['jam']} {label_judul(j)} | {ulang_teks(j)}")
        s = tanya("Nomor jadwal yang didaur ulang (Enter = batal)")
        if not s.isdigit():
            print("Dibatalkan.")
            return
        jid = int(s)

    j = c.execute("SELECT * FROM jadwal WHERE id=?", (jid,)).fetchone()
    if not j:
        print("Jadwal tidak ditemukan.")
        return
    print(f"Daur ulang #{j['id']} {j['judul']} ({ulang_teks(j)}, {j['jam']})")
    if j["aktif"]:
        print("(Jadwal asal masih aktif - ini membuat salinan terpisah.)")
    tampil_isi(j["catatan"])

    jam, tipe, param, akhir = j["jam"], j["tipe"], j["param"], None
    if cepat:
        mulai = cepat
    else:
        while True:
            mulai = baca_tgl(tanya("Mulai tanggal (h=hari ini, b=besok, +N, 10/3/26)", "h"), hari_ini())
            if mulai:
                break
            print("Format tanggal salah.")
        while True:
            jam = baca_jam(tanya("Jam (HH:MM)", j["jam"]))
            if jam:
                break
            print("Format jam salah.")
        print(f"Pengulangan semula: {ulang_teks(j)}")
        hasil = tanya_ulang(mulai, boleh_kosong=True)
        if hasil:
            tipe, param = hasil
        if tipe != "sekali":
            a = tanya("Berakhir tanggal (kosong = tanpa akhir)")
            if a:
                akhir = baca_tgl(a)
                if akhir is None:
                    print("Format salah, dianggap tanpa akhir.")

    nid = simpan_jadwal(c, j["judul"], j["catatan"], jam, mulai, tipe, param, akhir,
                        proyek=kol(j, "proyek"), nabung=kol(j, "nabung"), setor=kol(j, "setor", 0))
    catat(c, nid, None, "daur ulang", f"salinan dari #{j['id']}")
    catat(c, j["id"], None, "didaur ulang", f"jadi #{nid}")
    c.commit()
    print(f"Jadwal #{nid} dibuat dari #{j['id']}.")


# -------------------------------------------------------------- laporan
def hitung(c, jid):
    st = {"menunggu": 0, "selesai": 0, "batal": 0, "terlewat": 0}
    for r in c.execute("SELECT status, COUNT(*) n FROM kejadian WHERE jadwal_id=? GROUP BY status", (jid,)):
        st[r["status"]] = r["n"]
    return st


def teks_laporan(c, jid):
    j = c.execute("SELECT * FROM jadwal WHERE id=?", (jid,)).fetchone()
    if not j:
        return None
    st = hitung(c, jid)
    ak = {r["aksi"]: r["n"] for r in
          c.execute("SELECT aksi, COUNT(*) n FROM log WHERE jadwal_id=? GROUP BY aksi", (jid,))}
    total = sum(st.values())
    dasar = st["selesai"] + st["terlewat"]
    tingkat = f"{st['selesai'] * 100 // dasar}%" if dasar else "-"
    out = ["=" * LEBAR, f"LAPORAN JADWAL #{jid}"]
    out += bungkus(j["judul"].upper())
    out.append("-" * LEBAR)
    lb = 9
    out += kv("Ulang", ulang_teks(j), lb)
    out += kv("Jam", j["jam"], lb)
    out += kv("Mulai", fmt_tgl(date.fromisoformat(j["mulai"])), lb)
    if j["akhir"]:
        out += kv("Akhir", fmt_tgl(date.fromisoformat(j["akhir"])), lb)
    out += kv("Status", "AKTIF" if j["aktif"] else "BERHENTI", lb)
    if kol(j, "proyek"):
        out += kv("Proyek", kol(j, "proyek"), lb)
    if kol(j, "nabung"):
        out += kv("Nabung", teks_nabung(j), lb)
        tb = c.execute("SELECT COUNT(*), COALESCE(SUM(jumlah), 0) FROM tabungan WHERE jadwal_id=?",
                       (jid,)).fetchone()
        out += kv("Terkumpul", f"{rupiah(tb[1])} ({tb[0]}x setor)", lb)
    out.append("-" * LEBAR)
    out += kv("Muncul", f"{total}x", lb)
    out += kv("Selesai", st["selesai"], lb)
    out += kv("Menunggu", st["menunggu"], lb)
    out += kv("Batal", st["batal"], lb)
    out += kv("Terlewat", st["terlewat"], lb)
    out += kv("Ditunda", f"{ak.get('tunda', 0)}x", lb)
    out += kv("Diundur", f"{ak.get('mundur', 0)}x", lb)
    out += kv("Dicetak", f"{ak.get('dicetak', 0)}x", lb)
    out += kv("Tingkat", tingkat, lb)
    out.append("-" * LEBAR)
    out.append("RIWAYAT TERAKHIR")
    rw = c.execute(
        "SELECT * FROM log WHERE jadwal_id=? AND aksi NOT IN ('muncul','dicetak') "
        "ORDER BY id DESC LIMIT 8", (jid,)).fetchall()
    if not rw:
        out.append("(belum ada)")
    for r in reversed(rw):
        kid = f" ID{r['kejadian_id']}" if r["kejadian_id"] else ""
        out += bungkus(f"{r['waktu'][5:16]} {r['aksi'].upper()}{kid}")
        if r["detail"]:
            out += bungkus(r["detail"], awal="  ", lanjut="  ")
    out.append("=" * LEBAR)
    return "\n".join(out)


def ringkasan_semua(c):
    ber, sek, tun = kelompok(c)
    if not (ber or sek or tun):
        print("Belum ada jadwal.")
        return False
    print(f"{'#':<4}{'JUDUL':<22}{'OK':>4}{'TELAT':>6}{'BTL':>4}{'TNG':>4}")
    for nama, rows in (("BERULANG", ber), ("SEKALI", sek), ("SELESAI / BERHENTI", tun)):
        if not rows:
            continue
        print(judul_bagian(nama, len(rows)))
        for j in rows:
            st = hitung(c, j["id"])
            print(f"{j['id']:<4}{j['judul'][:21]:<22}{st['selesai']:>4}"
                  f"{st['terlewat']:>6}{st['batal']:>4}{st['menunggu']:>4}")
    print("OK=selesai TELAT=terlewat BTL=batal TNG=menunggu")
    print("Selesai/berhenti lebih rinci: e")
    return True


def laporan(c, arg):
    cetak = bool(arg) and arg[-1].lower() == "cetak"
    if cetak:
        arg = arg[:-1]
    if arg and arg[0].isdigit():
        ids = [int(arg[0])]
    elif cetak:
        ids = [r["id"] for r in c.execute("SELECT id FROM jadwal ORDER BY id")]
    else:
        if ringkasan_semua(c):
            s = tanya("Detail nomor jadwal (tambah 'cetak' untuk print, Enter = selesai)")
            if s and s.split()[0].isdigit():
                laporan(c, s.split())
        return
    bag = [t for t in (teks_laporan(c, i) for i in ids) if t]
    if not bag:
        print("Jadwal tidak ditemukan.")
        return
    teks = "\n\n".join(bag)
    print(teks)
    if cetak:
        cetak_bertahap(bag)


# ----------------------------------------------------------------- menu
# ======================================================================
# == PATCH tabungan-proyek v1 ==
# JADWAL NABUNG (laporan tabungan per nama) + NAMA PROYEK (laporan proyek)
# ======================================================================
TANPA_PROYEK = "(tanpa proyek)"
POLA_TAG_PROYEK = re.compile(r"(?<!\S)@(\S+)")
POLA_TAG_NABUNG = re.compile(r"(?<!\S)\$(\S+)")
POLA_NOMINAL_INPUT = re.compile(r"(?:rp\.?)?(\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?)(rb|ribu|k|jt|juta)?")


def migrasi_tabungan(c):
    """Kolom proyek/nabung/setor di tabel jadwal + tabel transaksi tabungan."""
    kolom = [r["name"] for r in c.execute("PRAGMA table_info(jadwal)")]
    for nama, tipe in (("proyek", "TEXT DEFAULT ''"), ("nabung", "TEXT DEFAULT ''"),
                       ("setor", "INTEGER DEFAULT 0")):
        if nama not in kolom:
            c.execute(f"ALTER TABLE jadwal ADD COLUMN {nama} {tipe}")
    c.execute("""CREATE TABLE IF NOT EXISTS tabungan(
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   waktu TEXT NOT NULL,
                   tgl TEXT NOT NULL,
                   nama TEXT NOT NULL,
                   jumlah INTEGER NOT NULL,      -- + setor, - tarik
                   jadwal_id INTEGER,
                   kejadian_id INTEGER,
                   proyek TEXT DEFAULT '',
                   ket TEXT DEFAULT '')""")
    c.commit()


def kol(r, nama, bawaan=""):
    """Ambil kolom dari Row/dict; kalau tidak ada atau NULL -> bawaan."""
    try:
        v = r[nama]
    except (IndexError, KeyError):
        return bawaan
    return bawaan if v is None else v


def label_judul(r):
    """Judul + @proyek + $tabungan untuk daftar di layar."""
    s = r["judul"]
    if kol(r, "proyek"):
        s += f" @{kol(r, 'proyek')}"
    if kol(r, "nabung"):
        s += f" ${kol(r, 'nabung')}"
    return s


def teks_nabung(r):
    nama = kol(r, "nabung")
    if not nama:
        return "-"
    setor = kol(r, "setor", 0)
    return f"{nama} {rupiah(setor)}" if setor else f"{nama} (nominal diisi saat setor)"


def rp_tanda(n):
    return ("+" if n >= 0 else "-") + rupiah(abs(n))


def rp_saldo(n):
    return rupiah(n) if n >= 0 else "-" + rupiah(-n)


def baca_nominal(s):
    """'20rb' '20.000' 'Rp20000' '1,5jt' '50k' -> angka; None kalau bukan nominal."""
    s = re.sub(r"\s+", "", str(s or "")).lower()
    m = POLA_NOMINAL_INPUT.fullmatch(s)
    if not m:
        return None
    angka, sat = m.group(1), m.group(2)
    if POLA_GRUP.fullmatch(angka):
        nilai = float(re.sub(r"[.,]", "", angka))
    else:
        nilai = float(angka.replace(",", "."))
    if sat:
        nilai *= 1_000_000 if sat in ("jt", "juta") else 1000
    return int(round(nilai))


def baca_nabung(s):
    """'Andri:20rb' | 'Andri 20rb' | 'Andri' -> (nama, nominal); None kalau nominal salah."""
    s = re.sub(r"(?i)rp\.?\s+", "rp", (s or "").strip())
    if not s:
        return None
    m = re.match(r"^(.+?)\s*[:=]\s*(\S+)$", s)
    if m:
        n = baca_nominal(m.group(2))
        return (m.group(1).strip(), n) if n is not None else None
    bag = s.rsplit(None, 1)
    if len(bag) == 2 and baca_nominal(bag[1]) is not None:
        return bag[0].strip(), baca_nominal(bag[1])
    return s, 0


def ambil_tag(judul):
    """'Nabung @Keluarga $Andri:20rb' -> ('Nabung', 'Keluarga', 'Andri:20rb'). _ = spasi."""
    p = POLA_TAG_PROYEK.findall(judul)
    n = POLA_TAG_NABUNG.findall(judul)
    judul = POLA_TAG_NABUNG.sub("", POLA_TAG_PROYEK.sub("", judul))
    judul = re.sub(r"\s+", " ", judul).strip()
    return (judul, p[-1].replace("_", " ") if p else "",
            n[-1].replace("_", " ") if n else "")


def daftar_nama(c, jenis):
    """Nama proyek / tabungan yang sudah ada (urut abjad, tanpa dobel besar-kecil huruf)."""
    if jenis == "proyek":
        q = "SELECT proyek FROM jadwal WHERE proyek != ''"
    else:
        q = "SELECT nabung FROM jadwal WHERE nabung != '' UNION SELECT nama FROM tabungan"
    hasil = {}
    for r in c.execute(q).fetchall():
        n = (r[0] or "").strip()
        if n and n.lower() not in hasil:
            hasil[n.lower()] = n
    return sorted(hasil.values(), key=str.lower)


def pilih_nama(c, jenis, teks):
    """Nomor di daftar -> nama itu; nama yang sudah ada (beda besar-kecil) -> ejaan lama."""
    teks = re.sub(r"\s+", " ", (teks or "").strip())
    ada = daftar_nama(c, jenis)
    if teks.isdigit() and 1 <= int(teks) <= len(ada):
        return ada[int(teks) - 1]
    for n in ada:
        if n.lower() == teks.lower():
            return n
    return teks


def cari_nama(c, jenis, teks):
    """Untuk laporan: nomor / nama / awalan nama yang unik -> nama; None kalau tidak ada."""
    teks = re.sub(r"\s+", " ", teks.strip())
    ada = daftar_nama(c, jenis)
    if teks.isdigit() and 1 <= int(teks) <= len(ada):
        return ada[int(teks) - 1]
    for n in ada:
        if n.lower() == teks.lower():
            return n
    mirip = [n for n in ada if n.lower().startswith(teks.lower())]
    return mirip[0] if len(mirip) == 1 else None


def tampil_pilihan(judul, ada):
    if ada:
        print(f"{judul}: " + " | ".join(f"{i} {n}" for i, n in enumerate(ada, 1)))


def tanya_proyek(c, lama=""):
    """-> nama proyek ('' = tanpa proyek)."""
    tampil_pilihan("Proyek", daftar_nama(c, "proyek"))
    s = tanya("Proyek (nomor/nama baru, " +
              ("Enter = tetap, - = kosongkan)" if lama else "Enter = tanpa proyek)"))
    if not s:
        return lama
    if s == "-":
        return ""
    return pilih_nama(c, "proyek", s)


def tanya_nabung(c, nama="", setor=0):
    """-> (nama tabungan, nominal per setor). Nama '' = bukan jadwal nabung."""
    tampil_pilihan("Tabungan", daftar_nama(c, "tabungan"))
    s = tanya("Jadwal nabung? nama tabungan (" +
              ("Enter = tetap, - = bukan nabung)" if nama else "Enter = bukan nabung)"))
    if s == "-":
        return "", 0
    if s:
        nama = pilih_nama(c, "tabungan", s)
    if not nama:
        return "", 0
    while True:
        n = baca_nominal(tanya("Nominal tiap setor (mis. 20rb; 0 = diisi saat setor)", str(setor or 0)))
        if n is not None:
            return nama, n
        print("Nominal tidak dikenali. Contoh: 20rb, 50.000, 1,5jt")


def tabung(c, nama, jumlah, jid=None, kid=None, ket="", proyek=""):
    """Catat satu transaksi tabungan (+ setor / - tarik). -> nomor transaksi."""
    cur = c.execute(
        "INSERT INTO tabungan(waktu,tgl,nama,jumlah,jadwal_id,kejadian_id,proyek,ket) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (sekarang(), hari_ini().isoformat(), nama, int(jumlah), jid, kid, proyek or "", ket or ""))
    return cur.lastrowid


def saldo_tabungan(c, nama):
    return c.execute("SELECT COALESCE(SUM(jumlah), 0) FROM tabungan WHERE nama = ? COLLATE NOCASE",
                     (nama,)).fetchone()[0]


def bulan_teks(ym):
    """'2026-12' -> 'Des 2026'"""
    return f"{BULAN_PENDEK[int(ym[5:7]) - 1]} {ym[:4]}"


def tingkat_teks(st):
    dasar = st["selesai"] + st["terlewat"]
    return f"{st['selesai'] * 100 // dasar}%" if dasar else "-"


# ---------------------------------------------------------- laporan tabungan
def stat_tabungan(c, nama):
    bln = hari_ini().strftime("%Y-%m")
    return c.execute(
        """SELECT COALESCE(SUM(jumlah), 0) AS saldo,
                  COALESCE(SUM(CASE WHEN jumlah > 0 THEN jumlah END), 0) AS masuk,
                  COALESCE(SUM(jumlah > 0), 0) AS n_masuk,
                  COALESCE(-SUM(CASE WHEN jumlah < 0 THEN jumlah END), 0) AS keluar,
                  COALESCE(SUM(jumlah < 0), 0) AS n_keluar,
                  COALESCE(SUM(CASE WHEN substr(tgl, 1, 7) = ? THEN jumlah END), 0) AS bulan,
                  MAX(tgl) AS akhir
           FROM tabungan WHERE nama = ? COLLATE NOCASE""", (bln, nama)).fetchone()


def teks_ringkas_tabungan(c):
    out = ["=" * LEBAR, "RINGKASAN TABUNGAN", fmt_tgl_panjang(hari_ini()), "-" * LEBAR]
    total = 0
    for i, nama in enumerate(daftar_nama(c, "tabungan"), 1):
        s = stat_tabungan(c, nama)
        total += s["saldo"]
        out += bungkus(f"{i} {nama.upper()}")
        out.append(f"  {'Saldo':<9}: {rp_saldo(s['saldo'])}")
        out.append(f"  {'Bulan ini':<9}: {rp_tanda(s['bulan'])}")
        out.append(f"  {'Setor':<9}: {s['n_masuk']}x | tarik {s['n_keluar']}x")
    out.append("-" * LEBAR)
    out.append(f"{'TOTAL':<8}{rp_saldo(total):>{LEBAR - 8}}")
    out.append("=" * LEBAR)
    return "\n".join(out)


def teks_tabungan(c, nama):
    s = stat_tabungan(c, nama)
    lb = 9
    out = ["=" * LEBAR, "LAPORAN TABUNGAN"]
    out += bungkus(nama.upper())
    out.append(fmt_tgl_panjang(hari_ini()))
    out.append("-" * LEBAR)
    out += kv("Saldo", rp_saldo(s["saldo"]), lb)
    out += kv("Setor", f"{rupiah(s['masuk'])} ({s['n_masuk']}x)", lb)
    out += kv("Tarik", f"{rupiah(s['keluar'])} ({s['n_keluar']}x)", lb)
    out += kv("Bulan ini", rp_tanda(s["bulan"]), lb)
    if s["n_masuk"]:
        out += kv("Rata2", f"{rupiah(s['masuk'] // s['n_masuk'])}/setor", lb)
    if s["akhir"]:
        out += kv("Terakhir", fmt_tgl(date.fromisoformat(s["akhir"])), lb)

    js = c.execute("SELECT * FROM jadwal WHERE nabung = ? COLLATE NOCASE ORDER BY aktif DESC, id",
                   (nama,)).fetchall()
    if js:
        out.append("-" * LEBAR)
        out.append("JADWAL NABUNG")
        tunggu_n = tunggu_rp = 0
        for j in js:
            st = hitung(c, j["id"])
            out += bungkus(f"#{j['id']} {j['judul']}" + ("" if j["aktif"] else " (BERHENTI)"))
            nom = rupiah(j["setor"]) if j["setor"] else "nominal bebas"
            out += bungkus(f"{ulang_teks(j)} | {nom}", awal="   ", lanjut="   ")
            out.append(f"   OK {st['selesai']} TNG {st['menunggu']} LWT {st['terlewat']}"
                       f" | {tingkat_teks(st)}")
            tunggu_n += st["menunggu"]
            tunggu_rp += st["menunggu"] * (j["setor"] or 0)
        if tunggu_n:
            out += kv("Blm setor", f"{tunggu_n}x" + (f" ({rupiah(tunggu_rp)})" if tunggu_rp else ""), lb)

    bl = c.execute(
        """SELECT substr(tgl, 1, 7) AS b,
                  COALESCE(SUM(CASE WHEN jumlah > 0 THEN jumlah END), 0) AS masuk,
                  COALESCE(-SUM(CASE WHEN jumlah < 0 THEN jumlah END), 0) AS keluar
           FROM tabungan WHERE nama = ? COLLATE NOCASE
           GROUP BY b ORDER BY b DESC LIMIT 6""", (nama,)).fetchall()
    if bl:
        out.append("-" * LEBAR)
        out.append(f"{'BULAN':<9}{'MASUK':>11} {'KELUAR':>10}")
        for r in bl:
            masuk = "+" + rupiah(r["masuk"])[3:] if r["masuk"] else "0"
            keluar = "-" + rupiah(r["keluar"])[3:] if r["keluar"] else "0"
            out.append(f"{bulan_teks(r['b']):<9}{masuk:>11} {keluar:>10}")

    rw = c.execute("SELECT * FROM tabungan WHERE nama = ? COLLATE NOCASE ORDER BY id DESC LIMIT 10",
                   (nama,)).fetchall()
    out.append("-" * LEBAR)
    out.append("RIWAYAT TERAKHIR")
    if not rw:
        out.append("(belum ada)")
    for r in rw:
        out.append(f"#{r['id']:<4}{tgl_pendek(r['tgl'])} {rp_tanda(r['jumlah']):>16}")
        ket = (f"ID {r['kejadian_id']} " if r["kejadian_id"] else "") + (r["ket"] or "")
        if ket.strip():
            out += bungkus(ket.strip(), awal="      ", lanjut="      ")
    out.append("=" * LEBAR)
    return "\n".join(out)


def transaksi_manual(c, masuk, arg):
    """tb setor <nama> <nominal> [ket] | tb tarik <nama> <nominal> [ket] (yang kurang ditanya)."""
    jenis = "SETOR" if masuk else "TARIK"
    nama, nominal, ket = " ".join(arg), None, ""
    for i, t in enumerate(arg):
        n = baca_nominal(t)
        if n:
            nama, nominal, ket = " ".join(arg[:i]), n, " ".join(arg[i + 1:])
            break
    ada = daftar_nama(c, "tabungan")
    if not nama:
        tampil_pilihan("Tabungan", ada)
        nama = tanya(f"{jenis} - nama tabungan (nomor/nama, Enter = batal)")
        if not nama:
            print("Dibatalkan.")
            return
    nama = pilih_nama(c, "tabungan", nama)
    if not nominal:
        while True:
            t = tanya(f"Nominal {jenis.lower()} {nama} (mis. 50rb, Enter = batal)")
            if not t:
                print("Dibatalkan.")
                return
            nominal = baca_nominal(t)
            if nominal:
                break
            print("Nominal tidak dikenali. Contoh: 50rb, 50.000, 1,5jt")
        ket = tanya("Keterangan (boleh kosong)")
    saldo = saldo_tabungan(c, nama)
    if not masuk and nominal > saldo:
        jwb = tanya(f"Saldo {nama} hanya {rp_saldo(saldo)}. Tetap tarik {rupiah(nominal)}? (y/n)", "n")
        if jwb.lower() != "y":
            print("Dibatalkan.")
            return
    if nama.lower() not in [n.lower() for n in ada]:
        print(f"(Tabungan baru: {nama})")
    jumlah = nominal if masuk else -nominal
    no = tabung(c, nama, jumlah, ket=ket or ("setor manual" if masuk else "tarik"))
    c.commit()
    print(f"{jenis} #{no} {nama}: {rp_tanda(jumlah)} -> saldo {rp_saldo(saldo_tabungan(c, nama))}")


def hapus_transaksi(c, arg):
    """tb hapus <no> : hapus satu transaksi tabungan (salah input)."""
    if not arg or not arg[0].isdigit():
        print("Pakai: tb hapus <no>  (no = angka # di riwayat 'tb <nama>')")
        return
    t = c.execute("SELECT * FROM tabungan WHERE id=?", (int(arg[0]),)).fetchone()
    if not t:
        print("Transaksi tidak ditemukan.")
        return
    print(f"#{t['id']} {tgl_pendek(t['tgl'])} {t['nama']} {rp_tanda(t['jumlah'])} {t['ket'] or ''}")
    if t["kejadian_id"]:
        print(f"(dari ID {t['kejadian_id']} - status ID itu tetap SELESAI)")
    if tanya("Hapus transaksi ini? (y/n)", "n").lower() != "y":
        print("Dibatalkan.")
        return
    c.execute("DELETE FROM tabungan WHERE id=?", (t["id"],))
    if t["jadwal_id"]:
        catat(c, t["jadwal_id"], t["kejadian_id"], "hapus setor", f"{t['nama']} {rp_tanda(t['jumlah'])}")
    c.commit()
    print(f"Dihapus. Saldo {t['nama']}: {rp_saldo(saldo_tabungan(c, t['nama']))}")


def menu_tabungan(c, arg):
    """tb | tb <nama/no> [cetak] | tb setor/tarik <nama> <nominal> [ket] | tb hapus <no>"""
    if arg and arg[0].lower() in ("setor", "+", "tarik", "-"):
        transaksi_manual(c, arg[0].lower() in ("setor", "+"), arg[1:])
        return
    if arg and arg[0].lower() in ("hapus", "del"):
        hapus_transaksi(c, arg[1:])
        return
    cetak = bool(arg) and arg[-1].lower() == "cetak"
    if cetak:
        arg = arg[:-1]
    if arg:
        nama = cari_nama(c, "tabungan", " ".join(arg))
        if not nama:
            print(f"Tabungan '{' '.join(arg)}' tidak ada. Ketik tb untuk daftar nama.")
            return
        teks = teks_tabungan(c, nama)
    else:
        if not daftar_nama(c, "tabungan"):
            print("Belum ada tabungan.")
            print("Buat jadwal nabung: t (isi nama tabungan), atau ketik")
            print("  Nabung harian $Andri:20rb##h0#h1")
            print("Setor langsung: tb setor Andri 50rb")
            return
        teks = teks_ringkas_tabungan(c)
    print(teks)
    if cetak:
        cetak_bertahap([teks])
    elif not arg:
        print("Rinci: tb <no/nama> | Cetak: tb <no> cetak")
        print("Setor/tarik: tb setor Andri 50rb | tb tarik Andri 20rb")
        s = tanya("Rinci nomor/nama (Enter = selesai)")
        if s:
            menu_tabungan(c, s.split())


# ---------------------------------------------------------- laporan proyek
def ringkas_proyek(c, nama):
    """Satu baris ringkasan proyek (tampil setelah ID diselesaikan)."""
    bln = hari_ini().strftime("%Y-%m")
    r = c.execute(
        """SELECT COALESCE(SUM(k.status = 'selesai'), 0) AS ok,
                  COALESCE(SUM(k.status = 'menunggu'), 0) AS tng,
                  COALESCE(SUM(k.status = 'selesai' AND substr(k.ditutup, 1, 7) = ?), 0) AS bl
           FROM kejadian k JOIN jadwal j ON j.id = k.jadwal_id
           WHERE j.proyek = ? COLLATE NOCASE""", (bln, nama)).fetchone()
    return f"PROYEK {nama}: {r['ok']} selesai ({r['bl']} bulan ini), {r['tng']} menunggu"


def stat_proyek(c, nama):
    """nama '' = jadwal tanpa proyek -> (daftar jadwal, hitungan status)."""
    bln = hari_ini().strftime("%Y-%m")
    js = c.execute("SELECT * FROM jadwal WHERE COALESCE(proyek, '') = ? COLLATE NOCASE "
                   "ORDER BY aktif DESC, id", (nama,)).fetchall()
    st = {"menunggu": 0, "selesai": 0, "batal": 0, "terlewat": 0, "bulan": 0}
    for r in c.execute(
            """SELECT k.status, COUNT(*) AS n,
                      COALESCE(SUM(substr(COALESCE(k.ditutup, ''), 1, 7) = ?), 0) AS bl
               FROM kejadian k JOIN jadwal j ON j.id = k.jadwal_id
               WHERE COALESCE(j.proyek, '') = ? COLLATE NOCASE GROUP BY k.status""", (bln, nama)):
        st[r["status"]] = r["n"]
        if r["status"] == "selesai":
            st["bulan"] = r["bl"]
    return js, st


def teks_ringkas_proyek(c):
    out = ["=" * LEBAR, "RINGKASAN PROYEK", fmt_tgl_panjang(hari_ini()), "-" * LEBAR]
    baris = [(str(i), n) for i, n in enumerate(daftar_nama(c, "proyek"), 1)]
    if c.execute("SELECT 1 FROM jadwal WHERE COALESCE(proyek, '') = ''").fetchone():
        baris.append(("0", ""))
    for no, nama in baris:
        js, st = stat_proyek(c, nama)
        aktif = sum(1 for j in js if j["aktif"])
        out += bungkus(f"{no} {(nama or TANPA_PROYEK).upper()}")
        out.append(f"  Jadwal {len(js)} (aktif {aktif}) | {tingkat_teks(st)}")
        out.append(f"  OK {st['selesai']} TNG {st['menunggu']} LWT {st['terlewat']} BTL {st['batal']}")
        if st["bulan"]:
            out.append(f"  Selesai bulan ini: {st['bulan']}")
    out.append("-" * LEBAR)
    out.append("OK=selesai TNG=menunggu")
    out.append("LWT=terlewat BTL=batal")
    out.append("=" * LEBAR)
    return "\n".join(out)


def teks_proyek(c, nama):
    js, st = stat_proyek(c, nama)
    lb = 9
    out = ["=" * LEBAR, "LAPORAN PROYEK"]
    out += bungkus((nama or TANPA_PROYEK).upper())
    out.append(fmt_tgl_panjang(hari_ini()))
    out.append("-" * LEBAR)
    out += kv("Jadwal", f"{len(js)} (aktif {sum(1 for j in js if j['aktif'])})", lb)
    out += kv("Selesai", f"{st['selesai']} (bulan ini {st['bulan']})", lb)
    out += kv("Menunggu", st["menunggu"], lb)
    out += kv("Terlewat", st["terlewat"], lb)
    out += kv("Batal", st["batal"], lb)
    out += kv("Tingkat", tingkat_teks(st), lb)
    nilai = 0
    for r in c.execute(
            """SELECT j.catatan, COUNT(*) AS n FROM kejadian k JOIN jadwal j ON j.id = k.jadwal_id
               WHERE k.status = 'selesai' AND COALESCE(j.proyek, '') = ? COLLATE NOCASE
               GROUP BY j.id""", (nama,)):
        nilai += hitung_nominal(r["catatan"])[0] * r["n"]
    if nilai:
        out += kv("Nilai isi", rupiah(nilai), lb)
    if nama:
        tb = c.execute("SELECT COUNT(*), COALESCE(SUM(jumlah), 0) FROM tabungan "
                       "WHERE proyek = ? COLLATE NOCASE", (nama,)).fetchone()
        if tb[0]:
            out += kv("Tabungan", f"{rupiah(tb[1])} ({tb[0]}x)", lb)

    out.append("-" * LEBAR)
    out.append("JADWAL")
    if not js:
        out.append("(belum ada)")
    for j in js[:20]:
        s2 = hitung(c, j["id"])
        out += bungkus(f"#{j['id']} {j['judul']}" + ("" if j["aktif"] else " (BERHENTI)"))
        out += bungkus(f"{ulang_teks(j)} | OK {s2['selesai']} TNG {s2['menunggu']}",
                       awal="   ", lanjut="   ")
    if len(js) > 20:
        out.append(f"... dan {len(js) - 20} jadwal lain")

    tunggu = c.execute(
        """SELECT k.id, k.tgl, k.jam, j.judul FROM kejadian k JOIN jadwal j ON j.id = k.jadwal_id
           WHERE k.status = 'menunggu' AND COALESCE(j.proyek, '') = ? COLLATE NOCASE
           ORDER BY k.tgl, k.jam LIMIT 10""", (nama,)).fetchall()
    if tunggu:
        out.append("-" * LEBAR)
        out.append("MENUNGGU")
        for k in tunggu:
            out += bungkus(f"ID {k['id']} {tgl_pendek(k['tgl'])} {k['jam']} {k['judul']}", lanjut="     ")

    rows = c.execute(
        """SELECT k.id, k.ditutup, j.judul,
                  (SELECT detail FROM log WHERE kejadian_id = k.id AND aksi = 'selesai'
                   ORDER BY id DESC LIMIT 1) AS det
           FROM kejadian k JOIN jadwal j ON j.id = k.jadwal_id
           WHERE k.status = 'selesai' AND COALESCE(j.proyek, '') = ? COLLATE NOCASE
           ORDER BY k.ditutup DESC, k.id DESC LIMIT 8""", (nama,)).fetchall()
    out.append("-" * LEBAR)
    out.append("SELESAI TERAKHIR")
    if not rows:
        out.append("(belum ada)")
    for k in rows:
        out += bungkus(f"ID {k['id']} {tgl_pendek(k['ditutup'] or '')} {k['judul']}", lanjut="     ")
        if k["det"]:
            out += bungkus(k["det"], awal="     ", lanjut="     ")
    out.append("=" * LEBAR)
    return "\n".join(out)


def atur_proyek(c, arg):
    """p atur 3,5,7-9 Rumah -> pasang proyek ke banyak jadwal. Nama '-' = lepas proyek."""
    if len(arg) < 2:
        print("Pakai: p atur <no jadwal> <nama proyek>")
        print("  p atur 3,5,7-9 Rumah   |   p atur 3 -  (lepas proyek)")
        return
    ids = set()
    for bag in arg[0].split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", bag.strip())
        if not m:
            print(f"Nomor jadwal '{bag}' tidak dikenal. Contoh: 3,5,7-9")
            return
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        ids.update(range(min(a, b), max(a, b) + 1))
    if len(ids) > 500:
        print("Terlalu banyak nomor sekaligus (maks 500).")
        return
    teks = " ".join(arg[1:])
    nama = "" if teks == "-" else pilih_nama(c, "proyek", teks)
    tanda = ",".join("?" * len(ids))
    rows = c.execute(f"SELECT id, judul, proyek FROM jadwal WHERE id IN ({tanda}) ORDER BY id",
                     sorted(ids)).fetchall()
    if not rows:
        print("Jadwal tidak ditemukan.")
        return
    for j in rows:
        if (j["proyek"] or "") != nama:
            c.execute("UPDATE jadwal SET proyek=? WHERE id=?", (nama, j["id"]))
            catat(c, j["id"], None, "ubah", f"proyek: {j['proyek'] or '-'} -> {nama or '-'}")
    c.commit()
    print(f"{len(rows)} jadwal -> " + (f"proyek {nama}" if nama else TANPA_PROYEK))
    for j in rows[:15]:
        print(f"  #{j['id']:<3} {j['judul']}")
    if len(rows) > 15:
        print(f"  ... dan {len(rows) - 15} lainnya")


def menu_proyek(c, arg):
    """p | p <nama/no> [cetak] | p 0 (tanpa proyek) | p atur <no jadwal> <nama>"""
    if arg and arg[0].lower() in ("atur", "set"):
        atur_proyek(c, arg[1:])
        return
    cetak = bool(arg) and arg[-1].lower() == "cetak"
    if cetak:
        arg = arg[:-1]
    if arg:
        t = " ".join(arg)
        if t in ("0", "-"):
            nama = ""
        else:
            nama = cari_nama(c, "proyek", t)
            if nama is None:
                print(f"Proyek '{t}' tidak ada. Ketik p untuk daftar proyek.")
                return
        teks = teks_proyek(c, nama)
    else:
        if not c.execute("SELECT 1 FROM jadwal").fetchone():
            print("Belum ada jadwal. Ketik: t")
            return
        teks = teks_ringkas_proyek(c)
    print(teks)
    if cetak:
        cetak_bertahap([teks])
    elif not arg:
        if not daftar_nama(c, "proyek"):
            print("Belum ada proyek. Pasang: p atur 3,5 NamaProyek")
            print("atau tag di judul: Beli semen @Rumah#...")
        print("Rinci: p <no/nama> | 0 = tanpa proyek | Cetak: p <no> cetak")
        s = tanya("Rinci nomor/nama (Enter = selesai)")
        if s:
            menu_proyek(c, s.split())


def bulk(c, lines):
    """Entri banyak jadwal: 1 baris = 1 jadwal (format tambah cepat).
    Baris kosong dan baris awali # (komentar) dilewati. Jadwal dobel dilewati."""
    ok = dobel = gagal = 0
    batch = (c.execute("SELECT COALESCE(MAX(batch), 0) FROM jadwal").fetchone()[0] or 0) + 1
    for no, s in enumerate(lines, 1):
        s = s.replace("\ufeff", "").strip()
        if not s or s.startswith("#"):
            continue
        hasil = tambah_cepat(c, s, diam=True, dobel=True)
        if hasil == "dobel":
            dobel += 1
        elif hasil:
            c.execute("UPDATE jadwal SET batch=? WHERE id=?", (batch, hasil))
            ok += 1
        else:
            gagal += 1
            print(f"   ^ baris {no} ditolak: {s[:40]}")
    c.commit()
    print(f"Bulk selesai: {ok} masuk, {dobel} dobel dilewati, {gagal} ditolak.")
    if ok:
        print(f"Batch #{batch} ({ok} jadwal). Salah? Batalkan dengan: ub")
    if ok and antrean(c):
        print("Ada jadwal jatuh tempo. Ketik: c (cetak)")


def batch_info(c):
    """Daftar batch bulk (terbaru dulu)."""
    return c.execute(
        """SELECT batch, COUNT(*) AS n, MIN(dibuat) AS waktu FROM jadwal
           WHERE batch IS NOT NULL GROUP BY batch ORDER BY batch DESC""").fetchall()


def hapus_banyak(c, ids):
    """Hapus total jadwal beserta kejadian dan log-nya."""
    for jid in ids:
        for tabel in ("log", "kejadian"):
            c.execute(f"DELETE FROM {tabel} WHERE jadwal_id=?", (jid,))
        c.execute("DELETE FROM jadwal WHERE id=?", (jid,))
    c.commit()


def undo_bulk(c, arg):
    """ub : batalkan bulk terakhir | ub list | ub N | ub id A-B"""
    if arg and arg[0].lower() in ("list", "daftar"):
        rows = batch_info(c)
        if not rows:
            print("Belum ada batch bulk tercatat.")
            return
        print(judul_bagian("BATCH BULK", len(rows)))
        for r in rows[:15]:
            print(f"#{r['batch']:<3} {r['waktu'][:16]}  {r['n']} jadwal")
        print("Batalkan: ub <no batch> | ub (yang terakhir)")
        return

    if arg and arg[0].lower() == "id":
        m = re.match(r"^(\d+)(?:-(\d+))?$", arg[1]) if len(arg) > 1 else None
        if not m:
            print("Pakai: ub id 40-70 (rentang nomor jadwal) atau ub id 45")
            return
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if b < a:
            a, b = b, a
        rows = c.execute("SELECT * FROM jadwal WHERE id BETWEEN ? AND ? ORDER BY id", (a, b)).fetchall()
        asal = f"nomor {a}-{b}"
    else:
        if arg and arg[0].isdigit():
            bid = int(arg[0])
        else:
            info = batch_info(c)
            if not info:
                print("Belum ada batch bulk. Untuk entri lama pakai: ub id 40-70")
                return
            bid = info[0]["batch"]
        rows = c.execute("SELECT * FROM jadwal WHERE batch=? ORDER BY id", (bid,)).fetchall()
        asal = f"batch #{bid}"

    if not rows:
        print(f"Tidak ada jadwal untuk {asal}.")
        return
    ids = [j["id"] for j in rows]
    print(f"Akan DIHAPUS TOTAL {len(rows)} jadwal ({asal}):")
    for j in rows[:10]:
        print(f"#{j['id']:<3} {label_judul(j)}")
    if len(rows) > 10:
        print(f"   ... dan {len(rows) - 10} lainnya")
    ada = c.execute(
        f"SELECT COUNT(*) FROM kejadian WHERE status='selesai' AND jadwal_id IN ({','.join('?' * len(ids))})",
        ids).fetchone()[0]
    if ada:
        print(f"PERINGATAN: {ada} kejadian sudah SELESAI, riwayatnya ikut terhapus.")
    try:
        jwb = input("Hapus? (y/n): ")
    except EOFError:
        jwb = "n"
    if jwb.strip().lower() != "y":
        print("Dibatalkan.")
        return
    hapus_banyak(c, ids)
    print(f"{len(rows)} jadwal dihapus.")


def bulk_tempel(c):
    """Mode tempel di menu: tempel banyak baris, akhiri dengan baris kosong."""
    print("Tempel baris jadwal (1 baris = 1 jadwal).")
    print("Selesai: baris kosong atau ketik 'selesai'.")
    baris = []
    while True:
        try:
            s = input("  > ")
        except EOFError:
            break
        if not s.strip() or s.strip().lower() == "selesai":
            break
        baris.append(s)
    if baris:
        bulk(c, baris)
    else:
        print("Tidak ada baris.")


MENU = """\
====================================
 SEHARI-HARI
  h  Hari ini + terlewat (rinci)
  c  Cetak ke RawBT (1x sehari)
  cu Cetak ulang satu ID
 AGENDA
  d  Terlewat, hari ini, besok,
     minggu depan
  r  Jadwal berulang
 KELOLA JADWAL
  t  Tambah jadwal (dipandu)
  b  Bulk: tempel banyak jadwal
  ub Batalkan bulk terakhir
  u  Ubah jadwal (judul/jam/ulang)
  i  Isi / catatan jadwal
  s  Stop jadwal (riwayat tetap)
  k  Hapus jadwal (total)
 LAPORAN
  l  Laporan per jadwal
  e  Laporan selesai
  y  Daur ulang jadwal selesai
 TABUNGAN & PROYEK
  tb Laporan tabungan per nama
  tb setor/tarik Andri 50rb
  p  Laporan per proyek
  p atur 3,5 NamaProyek
 LAINNYA
  m  Menu | ? Bantuan | q Keluar
------------------------------------
 TAMBAH CEPAT (langsung ketik):
  Judul#isi#mulai#ulang#sampai#jam
  Tag judul: @Proyek $Nama:20rb
 TANDAI ID DARI KERTAS:
  12 selesai   12t tunda   12m mundur
  12b batal    12x stop seri
  12 25rb  nabung nominal lain
===================================="""

BANTUAN = """
MENU (ketik hurufnya atau kata lengkapnya)
 h hari | c cetak | cu cetak ulang | t tambah
 d agenda | r berulang | l laporan | e selesai | y daur ulang
 u ubah | i isi | s stop | k hapus | m menu | ? bantuan | q keluar
 tb tabungan | p proyek
 Enter kosong = tampilkan menu.
 u, i, s, k, l boleh diikuti nomor jadwal: u 3 | i 3 | s 3 | k 3 | l 3 cetak
 Kalau nomor tidak ditulis, daftar tampil lalu ditanya.
 c 12 = cetak satu ID saja.

ATURAN CETAK
 Satu jadwal hanya dicetak 1x per hari (tidak bisa dobel).
 Jadwal terlewat ikut dicetak hanya saat terlewat 4, 8, 12, ... hari.
 Di kertas ada tulisan besar "TERLEWAT N HARI" di paling atas.
 Cetak satu ID (c 12) boleh kapan saja, tidak kena kelipatan 4.
 Terlewat lebih dari BATAS_TELAT_HARI (di atas file) ditutup otomatis.
 Tunda (12t) ke besok: besok tercetak sebagai jadwal hari itu.
 Daftar 'h' menandai jadwal yang sudah dicetak hari ini.
 Perlu cetak lagi hari ini (kertas habis/macet)? pakai cu.

AGENDA (d)
 Bagian: TERLEWAT | HARI INI | BESOK | MINGGU DEPAN (lusa s/d H+7).
 Jadwal berulang yang belum muncul ikut dihitung. ID '-' artinya
 belum punya ID, baru dapat ID pada harinya. [Rp ...] = total isi.
 d semua = daftar semua jadwal per kelompok.
 r       = jadwal berulang (harian/mingguan/bulanan/tahunan)
           + kapan muncul berikutnya.

CETAK ULANG (cu)
 cu 12   cetak ulang ID 12 (di kertas tertulis ULANG ke-N)
 cu      tampil yang sudah pernah dicetak, lalu tanya ID
 Hanya untuk jadwal yang masih menunggu. Tidak kena aturan 1x/hari.

LAPORAN SELESAI (e) & DAUR ULANG (y)
 e       jadwal selesai/berhenti + 15 kejadian selesai terakhir
 e 50    tampilkan 50 terakhir
 y 7     salin jadwal #7 jadi jadwal baru (ditanya tanggal, jam,
         pengulangan). Jadwal lama dan riwayatnya tetap.
 y 7 b   langsung mulai besok, jam dan pengulangan sama
 y       tampil daftar selesai/berhenti lalu tanya nomor

TAMBAH CEPAT (satu baris, dipisah #) - langsung ketik di sini
 Judul#isi#mulai#ulang#sampai#jam#proyek#nabung
 isi   : boleh banyak baris, pisahkan baris dengan ;
 mulai : h0 hari ini, h1 besok, h2... atau tanggal 10/3/26
 ulang : h7 tiap 7 hari | M2 tiap 2 minggu | b1 tiap bulan
         t1 tiap tahun | atau nama hari: sen,rab
         (kosong = sekali)
 sampai: tanggal berakhir, mis. 10/3/27 (kosong = tanpa akhir)
 jam   : mis. 07:30 (kosong = 08:00)
 proyek: nama proyek (atau tag @Proyek di judul)
 nabung: Nama:nominal, mis. Andri:20rb (atau tag $Andri:20rb)
 Contoh:
  Bayar listrik#lunas sebelum tgl 20#h0#b1
  Belanja#gula 15rb; telur 28rb; beras Rp65.000#h0
  Siram kebun##h0#h1
  Rapat tim#ruang A#h1#sen,rab#10/3/27#09:00
  Setor bank#          (sekali, hari ini)

BULK (b) - banyak jadwal sekaligus
 Menu: ketik b, tempel baris, akhiri dengan baris kosong.
 Dari file: python jadwal.py bulk < file.txt
            python jadwal.py bulk file.txt
 Baris awali # = komentar. Baris dobel otomatis dilewati.
 Pastikan baris terakhir diakhiri Enter.
 Salah masuk? ub = hapus semua jadwal dari bulk TERAKHIR.
 ub list = daftar batch | ub 3 = batalkan batch no 3
 ub id 40-70 = hapus rentang nomor jadwal (entri lama tanpa batch)
 Selalu tampil daftar + konfirmasi y/n sebelum dihapus.

UBAH JADWAL (u)
 Pilih nomor: 1 judul | 2 jam | 3 mulai | 4 ulang | 5 akhir | 6 isi
 7 proyek | 8 nabung
 (9 aktifkan lagi, muncul jika jadwal sudah berhenti)
 Bisa ubah beberapa hal berturut-turut, Enter kosong = selesai.
 Ubah mulai/ulang/akhir: kemunculan menunggu yang tidak cocok lagi
 dibatalkan, jadwal dihitung ulang dari hari ini. Riwayat tetap.
 Ubah jam: kemunculan menunggu yang belum digeser ikut jam baru.

ISI JADWAL (banyak baris + total otomatis)
 Lewat 't' atau 'i': Enter = baris baru, baris kosong = selesai.
 DIJUMLAH : Rp5000, Rp 5.000, 5.000, 15rb, 15 ribu, 15k,
            1,5jt, 2 juta, 150000 (angka polos min 5 digit)
 TIDAK    : 3, 2 kali, lantai 12, 2026, 07:30, 10/3/26,
            0812345678, 5kg
 Baris yang diawali "total" dilewati (tidak dihitung ulang).
 Hasil tampil sebagai TOTAL di layar dan di kertas.
 Di kertas tiap baris diberi tanda depan (PENANDA_ISI di atas file),
 baris panjang menjorok rapi. Penanda yang diketik sendiri
 (-, *, 1.) dipakai apa adanya.

TABUNGAN (tb) - jadwal nabung untuk banyak nama
 Jadwal nabung = jadwal biasa + nama tabungan + nominal setor.
 Buat: t (dipandu, isi "nama tabungan" dan nominal), atau
   Nabung harian $Andri:20rb##h0#h1
   Nabung umroh $Dana_Umroh:50rb##h0#b1   (_ = spasi)
 Ketik ID-nya (12) = SELESAI + setoran masuk tabungan.
 Nominal lain hari itu: 12 25rb   (nominal 0 = wajib ditulis)
 Batal/tunda (12b, 12t) tidak menambah tabungan.
 tb               ringkasan semua nama + total
 tb Andri / tb 1  rinci: saldo, per bulan, jadwal, riwayat
 tb Andri cetak   cetak laporan ke RawBT
 tb setor Andri 50rb [ket]  setor di luar jadwal
 tb tarik Andri 20rb [ket]  ambil/pakai tabungan
 tb hapus 31      hapus transaksi no 31 (salah input)
 Setoran tetap tersimpan walau jadwalnya dihapus.

PROYEK (p) - nama proyek untuk semua jadwal
 Pasang: t (dipandu), u <no> lalu pilih 7, tag di judul:
   Beli semen @Rumah#3 sak 195rb#h1   (@Renovasi_Rumah = spasi)
 Banyak sekaligus: p atur 3,5,7-9 Rumah  |  p atur 3 - (lepas)
 Ketik ID (12) jadwal berproyek -> langsung tampil ringkasannya.
 p                ringkasan semua proyek
 p Rumah / p 1    rinci: jadwal, menunggu, selesai terakhir,
                  nilai isi (total nominal isi yang sudah selesai)
 p 0              jadwal tanpa proyek
 p Rumah cetak    cetak laporan proyek
 Di terminal, tanda $ wajib di dalam kutip tunggal:
   python jadwal.py 'Nabung $Andri:20rb##h0#h1'

KODE DI KERTAS (ketik di sini)
 12              SELESAI (boleh + catatan: 12 sudah lunas)
 12 25rb         SELESAI jadwal nabung, nominal lain
 12t [N]         TUNDA N hari dari hari ini (bawaan 1)
 12m [N|HH:MM]   MUNDUR N jam dari sekarang (bawaan 1) / ke jam tertentu
 12b             BATAL (hanya yang ini, seri lanjut)
 12x             STOP seluruh seri
"""

ALIAS = {"h": "hari", "c": "cetak", "cu": "cetakulang", "t": "tambah", "d": "agenda",
         "r": "berulang", "l": "laporan", "e": "selesai", "y": "daur",
         "u": "ubah", "i": "isi", "s": "stop", "k": "hapus", "m": "menu", "?": "bantuan", "q": "keluar", "b": "bulk", "ub": "undobulk", "undo": "undobulk",
         "tb": "tabungan", "tab": "tabungan", "p": "proyek", "pr": "proyek"}


def tampil_menu(c):
    n = len(antrean(c))
    print("=" * 36)
    print(" JADWAL CETAK | " + fmt_tgl_panjang(hari_ini()))
    print(f" {n} jadwal menunggu (ketik h / c)" if n else " Tidak ada jadwal menunggu")
    print(MENU)


def jalankan(c, baris):
    kata = baris.split()
    if not kata:
        tampil_menu(c)
        return True
    if baris.lstrip().startswith("#"):      # komentar diabaikan
        return True
    cmd, arg = ALIAS.get(kata[0].lower(), kata[0].lower()), kata[1:]
    if KODE.match(kata[0]):
        proses(c, kata)
    elif cmd == "tambah" and arg:                       # t Judul#isi#...
        tambah_cepat(c, baris[len(kata[0]):].strip())
    elif "#" in baris:
        tambah_cepat(c, baris)
    elif cmd in ("keluar", "exit"):
        return False
    elif cmd == "menu":
        tampil_menu(c)
    elif cmd == "bulk":
        bulk_tempel(c)
    elif cmd == "undobulk":
        undo_bulk(c, arg)
    elif cmd in ("bantuan", "help"):
        print(BANTUAN)
    elif cmd == "tambah":
        tambah(c)
    elif cmd == "agenda":
        if arg and arg[0].lower() in ("semua", "all"):
            daftar(c)
        else:
            agenda(c)
    elif cmd == "daftar":
        daftar(c)
    elif cmd == "berulang":
        berulang(c)
    elif cmd == "hari":
        tampil_antrean(c)
    elif cmd == "cetak":
        cetak_antrean(c, int(arg[0]) if arg and arg[0].isdigit() else None)
    elif cmd == "cetakulang":
        cetak_ulang(c, arg)
    elif cmd == "selesai":
        laporan_selesai(c, arg)
    elif cmd == "daur":
        daur_ulang(c, arg)
    elif cmd == "laporan":
        laporan(c, arg)
    elif cmd == "tabungan":
        menu_tabungan(c, arg)
    elif cmd == "proyek":
        menu_proyek(c, arg)
    elif cmd == "ubah":
        ubah(c, arg)
    elif cmd == "isi":
        ubah_isi(c, arg)
    elif cmd == "stop":
        stop(c, arg)
    elif cmd == "hapus":
        hapus(c, arg)
    else:
        print("Perintah tidak dikenal. Ketik m (menu) atau ? (bantuan)")
    return True


def main():
    c = koneksi()
    sinkron(c)
    if len(sys.argv) > 1:
        if sys.argv[1].lower() == "bulk":
            if len(sys.argv) > 2:           # python jadwal.py bulk file.txt
                with open(sys.argv[2], encoding="utf-8") as f:
                    bulk(c, f.read().splitlines())
            else:                           # python jadwal.py bulk < file.txt
                bulk(c, sys.stdin.read().splitlines())
            return
        jalankan(c, " ".join(sys.argv[1:]))
        return
    tampil_menu(c)
    while True:
        try:
            baris = input("jadwal (m=menu)> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        try:
            sinkron(c)
            if not jalankan(c, baris):
                break
        except KeyboardInterrupt:
            print("\nDibatalkan.")
        except Exception as e:  # jangan sampai menu mati karena satu salah ketik
            print("Error:", e)


# ======================================================================
# == PATCH proyek v2 ==
# Jadwal dikelompokkan per proyek, proyek ditanya saat tambah jadwal,
# menu proyek untuk melihat isi proyek. (Fungsi di bawah menimpa versi lama.)
# ======================================================================
def tag_proyek(nama):
    return "@" + nama.replace(" ", "_")


def no_proyek(c, nama):
    """Nomor proyek di daftar (0 = tanpa proyek / tidak ada)."""
    for i, n in enumerate(daftar_nama(c, "proyek"), 1):
        if n.lower() == (nama or "").lower():
            return i
    return 0


def baris_tag_proyek(c):
    ada = daftar_nama(c, "proyek")
    if not ada:
        return " PROYEK: belum ada. Pakai tag @Nama di judul"
    teks = " PROYEK: " + " | ".join(f"{i} {tag_proyek(n)}" for i, n in enumerate(ada, 1))
    return "\n".join(textwrap.wrap(teks, 36, subsequent_indent="   "))


def ringkas_nomor(ids):
    """[3,4,5,9] -> '3-5,9'"""
    ids = sorted(set(ids))
    bag, a, b = [], ids[0], ids[0]
    for x in ids[1:]:
        if x == b + 1:
            b = x
            continue
        bag.append(f"{a}" if a == b else f"{a}-{b}")
        a = b = x
    bag.append(f"{a}" if a == b else f"{a}-{b}")
    return ",".join(bag)


def ingat_proyek(c, ids):
    """Pengingat jadwal yang belum punya proyek."""
    no = ringkas_nomor(ids)
    print(f"! {len(ids)} jadwal TANPA PROYEK: #{no}")
    ada = daftar_nama(c, "proyek")
    if ada:
        print("  " + " | ".join(f"{i} {n}" for i, n in enumerate(ada, 1)))
        print(f"  Pasang: p atur {no} <no/nama proyek>")
    else:
        print(f"  Pasang: p atur {no} NamaProyek")


def label_tanpa_proyek(r):
    """Judul + $tabungan (proyek tidak ditulis karena sudah dikelompokkan)."""
    s = r["judul"]
    if kol(r, "nabung"):
        s += f" ${kol(r, 'nabung')}"
    return s


def kelompok_proyek(c):
    """[(nama, [jadwal])] urut nama proyek, tanpa proyek paling akhir."""
    grup = {}
    for j in c.execute("SELECT * FROM jadwal ORDER BY aktif DESC, jam, id").fetchall():
        n = (kol(j, "proyek") or "").strip()
        grup.setdefault(n.lower(), [n, []])[1].append(j)
    hasil = sorted((v for k, v in grup.items() if k), key=lambda v: v[0].lower())
    if "" in grup:
        hasil.append(grup[""])
    return hasil


# ---------------------------------------- 1. semua jadwal per proyek
def daftar(c):
    grup = kelompok_proyek(c)
    if not grup:
        print("Belum ada jadwal. Ketik: t")
        return
    for nama, js in grup:
        aktif = sum(1 for j in js if j["aktif"])
        print(f"== {no_proyek(c, nama)} {(nama or TANPA_PROYEK).upper()} "
              f"({len(js)}, aktif {aktif}) ==")
        for j in js:
            stop_ = "" if j["aktif"] else " [BERHENTI]"
            print(f"#{j['id']:<3} {j['jam']} {label_tanpa_proyek(j)} | {ulang_teks(j)}{stop_}")
    print("Isi proyek: p <no> | Pindah: p atur <no jadwal> <proyek>")


# ---------------------------------------- 2. proyek saat tambah jadwal
def tanya_proyek(c, lama=""):
    """-> nama proyek ('' = tanpa proyek). Daftar proyek selalu ditampilkan."""
    ada = daftar_nama(c, "proyek")
    print("-- Proyek --")
    if ada:
        for i, n in enumerate(ada, 1):
            js, st = stat_proyek(c, n)
            print(f" {i:>2} {n} ({sum(1 for j in js if j['aktif'])} aktif)")
    else:
        print(" (belum ada proyek, ketik nama untuk membuat)")
    while True:
        if lama:
            s = tanya(f"Proyek (nomor/nama baru, Enter = tetap '{lama}', 0 = kosongkan)")
            if not s:
                return lama
        else:
            s = tanya("Proyek (nomor/nama baru, 0/Enter = tanpa proyek)")
            if not s:
                return ""
        if s in ("0", "-"):
            return ""
        if s.isdigit() and not 1 <= int(s) <= len(ada):
            print(f"Nomor {s} tidak ada. Pilih 1-{len(ada)} atau ketik nama.")
            continue
        nama = pilih_nama(c, "proyek", s.replace("_", " "))
        if nama.lower() not in [n.lower() for n in ada]:
            print(f"(Proyek baru: {nama})")
        return nama


def tambah(c):
    print("-- Jadwal baru (judul kosong = batal) --")
    print(baris_tag_proyek(c))
    judul = tanya("Judul (boleh tag @Proyek $Nama:20rb)")
    judul, t_proyek, t_nabung = ambil_tag(judul or "")
    if not judul:
        print("Dibatalkan.")
        return
    if t_proyek:
        proyek = pilih_nama(c, "proyek", t_proyek)
        print(f"Proyek: {proyek}")
    else:
        proyek = tanya_proyek(c)
    print("Isi / catatan (boleh kosong).")
    print("Enter = baris baru, baris kosong = selesai.")
    print("Nominal (15.000, Rp5000, 15rb, 1,5jt) dijumlah otomatis.")
    catatan = baca_isi()
    while True:
        jam = baca_jam(tanya("Jam (HH:MM)", "08:00"))
        if jam:
            break
        print("Format jam salah.")
    while True:
        mulai = baca_tgl(tanya("Tanggal (h=hari ini, b=besok, +N/-N hari, YYYY-MM-DD)", "h"), hari_ini())
        if mulai:
            break
        print("Format tanggal salah.")
    tipe, param = tanya_ulang(mulai)
    akhir = None
    if tipe != "sekali":
        a = tanya("Berakhir tanggal (kosong = tanpa akhir)")
        if a:
            akhir = baca_tgl(a)
            if akhir is None:
                print("Format salah, dianggap tanpa akhir.")
    nb = baca_nabung(t_nabung) if t_nabung else None
    if nb:
        nabung, setor = pilih_nama(c, "tabungan", nb[0]), nb[1]
    else:
        nabung, setor = tanya_nabung(c)
    simpan_jadwal(c, judul, catatan, jam, mulai, tipe, param, akhir,
                  proyek=proyek, nabung=nabung, setor=setor)


_tambah_cepat_v1 = tambah_cepat


def tambah_cepat(c, teks, diam=False, dobel=False):
    hasil = _tambah_cepat_v1(c, teks, diam=diam, dobel=dobel)
    if not diam and isinstance(hasil, int):
        j = c.execute("SELECT proyek FROM jadwal WHERE id=?", (hasil,)).fetchone()
        if j and not (j["proyek"] or ""):
            ingat_proyek(c, [hasil])
    return hasil


_bulk_v1 = bulk


def bulk(c, lines):
    sebelum = c.execute("SELECT COALESCE(MAX(batch), 0) FROM jadwal").fetchone()[0] or 0
    _bulk_v1(c, lines)
    ids = [r[0] for r in c.execute(
        "SELECT id FROM jadwal WHERE batch > ? AND COALESCE(proyek, '') = ''", (sebelum,))]
    if ids:
        ingat_proyek(c, ids)


# ---------------------------------------- 3. menu proyek & isi proyek
def daftar_proyek_layar(c):
    baris = [(str(i), n) for i, n in enumerate(daftar_nama(c, "proyek"), 1)]
    if c.execute("SELECT 1 FROM jadwal WHERE COALESCE(proyek, '') = ''").fetchone():
        baris.append(("0", ""))
    print(f"DAFTAR PROYEK ({len(daftar_nama(c, 'proyek'))})")
    print(f"{'NO':>3} {'NAMA':<15}{'JDW':>4}{'AKT':>4}{'TNG':>4}{'OK':>4}")
    for no, nama in baris:
        js, st = stat_proyek(c, nama)
        aktif = sum(1 for j in js if j["aktif"])
        print(f"{no:>3} {(nama or TANPA_PROYEK)[:15]:<15}{len(js):>4}{aktif:>4}"
              f"{st['menunggu']:>4}{st['selesai']:>4}")
    print("JDW=jadwal AKT=aktif TNG=menunggu OK=selesai")
    print("Isi: p <no> | Semua per proyek: pd")
    print("Laporan: p <no> lap | Cetak: p <no> cetak")
    print("Ganti nama: p ganti <no> <nama baru>")


def tampil_isi_proyek(c, nama):
    js, st = stat_proyek(c, nama)
    no = no_proyek(c, nama)
    aktif = sum(1 for j in js if j["aktif"])
    print("=" * 36)
    print(f"PROYEK {no} {nama.upper()}" if nama else TANPA_PROYEK.upper())
    print(f"{len(js)} jadwal (aktif {aktif}) | {tingkat_teks(st)}")
    print(f"OK {st['selesai']} TNG {st['menunggu']} LWT {st['terlewat']} BTL {st['batal']}")
    ids = {j["id"] for j in js}

    kerja = [k for k in antrean(c) if k["jadwal_id"] in ids]
    print(judul_bagian("PERLU DIKERJAKAN", len(kerja)))
    for k in kerja:
        tl = hari_telat(k)
        ket = f"terlewat {tl} hari" if tl else "hari ini"
        print(f"{k['id']:>4}  {tgl_pendek(k['tgl'])} {k['jam']}  {label_tanpa_proyek(k)} ({ket})")
    if not kerja:
        print("   (kosong)")

    hi = hari_ini()
    ujung = hi + timedelta(days=JANGKAUAN_AGENDA)
    depan = [r for r in mendatang(c, hi + timedelta(days=1), ujung) if r["jid"] in ids]
    print(judul_bagian(f"AKAN DATANG s/d {ujung:%d/%m}", len(depan)))
    for r in depan:
        print(baris_agenda(r["kid"], r["tgl"], r["jam"], r["judul"], r["ket"], r["catatan"]))
    if not depan:
        print("   (kosong)")

    for bagian, rows in (
            ("BERULANG", [j for j in js if j["aktif"] and j["tipe"] != "sekali"]),
            ("SEKALI", [j for j in js if j["aktif"] and j["tipe"] == "sekali"]),
            ("SELESAI / BERHENTI", [j for j in js if not j["aktif"]])):
        if not rows:
            continue
        print(judul_bagian(bagian, len(rows)))
        for j in rows:
            s2 = hitung(c, j["id"])
            print(f"#{j['id']:<3} {j['jam']} {label_tanpa_proyek(j)}")
            if j["tipe"] == "sekali":
                info = f"Sekali {fmt_tgl(date.fromisoformat(j['mulai']))}"
            else:
                info = ulang_teks(j)
                if j["aktif"]:
                    nx = berikutnya(j)
                    info += f" | berikut {fmt_tgl(nx) if nx else '-'}"
            print(f"     {info} | OK {s2['selesai']}")
            tampil_isi(j["catatan"], indent="     ")
    if not js:
        print("(belum ada jadwal di proyek ini)")

    print("-" * 36)
    if nama:
        print(f"Tambah: Judul {tag_proyek(nama)}#isi#h0")
        print(f"Masukkan jadwal lain: p atur <no jadwal> {no}")
        print(f"Laporan: p {no} lap | Cetak: p {no} cetak")
    else:
        print("Pasang proyek: p atur <no jadwal> <no/nama proyek>")


def ganti_nama_proyek(c, arg):
    """p ganti <no/nama> <nama baru> -> semua jadwal & tabungan ikut. Nama yang sudah ada = digabung."""
    if len(arg) < 2:
        print("Pakai: p ganti <no/nama lama> <nama baru>   mis. p ganti 2 Kebun Cabai")
        return
    lama = cari_nama(c, "proyek", arg[0].replace("_", " "))
    if not lama:
        print(f"Proyek '{arg[0]}' tidak ada.")
        return
    baru = " ".join(arg[1:]).replace("_", " ").strip()
    gabung = baru.lower() != lama.lower() and baru.lower() in [n.lower() for n in daftar_nama(c, "proyek")]
    baru = pilih_nama(c, "proyek", baru)
    if tanya(f"Ganti proyek '{lama}' -> '{baru}'" + (" (DIGABUNG)" if gabung else "") + "? (y/n)",
             "n").lower() != "y":
        print("Dibatalkan.")
        return
    ids = [r[0] for r in c.execute("SELECT id FROM jadwal WHERE proyek = ? COLLATE NOCASE", (lama,))]
    for jid in ids:
        catat(c, jid, None, "ubah", f"proyek: {lama} -> {baru}")
    c.execute("UPDATE jadwal SET proyek=? WHERE proyek = ? COLLATE NOCASE", (baru, lama))
    c.execute("UPDATE tabungan SET proyek=? WHERE proyek = ? COLLATE NOCASE", (baru, lama))
    c.commit()
    print(f"{len(ids)} jadwal pindah ke proyek {baru}.")


def menu_proyek(c, arg):
    """p | p <no/nama> | p <no> lap | p <no> cetak | p atur | p ganti | p semua"""
    a0 = arg[0].lower() if arg else ""
    if a0 in ("atur", "set"):
        atur_proyek(c, arg[1:])
        return
    if a0 in ("ganti", "rename"):
        ganti_nama_proyek(c, arg[1:])
        return
    if a0 in ("semua", "all", "daftar"):
        daftar(c)
        return
    if not c.execute("SELECT 1 FROM jadwal").fetchone():
        print("Belum ada jadwal. Ketik: t")
        return
    mode = ""
    if arg and arg[-1].lower() in ("cetak", "lap", "laporan"):
        mode, arg = arg[-1].lower(), arg[:-1]
    if not arg:
        if mode:
            teks = teks_ringkas_proyek(c)
            print(teks)
            if mode == "cetak":
                cetak_bertahap([teks])
            return
        daftar_proyek_layar(c)
        s = tanya("Lihat isi proyek no/nama (Enter = selesai)")
        if s:
            menu_proyek(c, s.split())
        return
    t = " ".join(arg).replace("_", " ")
    nama = "" if t in ("0", "-") else cari_nama(c, "proyek", t)
    if nama is None:
        print(f"Proyek '{t}' tidak ada. Ketik p untuk daftar proyek.")
        return
    if mode:
        teks = teks_proyek(c, nama)
        print(teks)
        if mode == "cetak":
            cetak_bertahap([teks])
        return
    tampil_isi_proyek(c, nama)


# ---------------------------------------- menu & perintah
MENU = MENU.replace(
    """ TABUNGAN & PROYEK
  tb Laporan tabungan per nama
  tb setor/tarik Andri 50rb
  p  Laporan per proyek
  p atur 3,5 NamaProyek""",
    """ PROYEK
  p  Daftar proyek
  p 1  Isi proyek no 1
  pd Semua jadwal per proyek
  p atur 3,5 NamaProyek
  p ganti 1 NamaBaru
 TABUNGAN
  tb Laporan tabungan per nama
  tb setor/tarik Andri 50rb""")


def tampil_menu(c):
    n = len(antrean(c))
    print("=" * 36)
    print(" JADWAL CETAK | " + fmt_tgl_panjang(hari_ini()))
    print(f" {n} jadwal menunggu (ketik h / c)" if n else " Tidak ada jadwal menunggu")
    print(MENU)
    print(baris_tag_proyek(c))


_jalankan_v1 = jalankan


def jalankan(c, baris):
    kata = baris.split()
    if kata and kata[0].lower() == "pd":
        daftar(c)
        return True
    return _jalankan_v1(c, baris)


BANTUAN += """
PROYEK v2
 p              daftar proyek (jumlah jadwal, menunggu, selesai)
 p 1 / p Rumah  ISI proyek: perlu dikerjakan, akan datang,
                jadwal berulang, sekali, selesai + isi catatan
 p 1 lap        laporan ringkas | p 1 cetak = cetak ke RawBT
 p 0            jadwal tanpa proyek
 pd / d semua   SEMUA jadwal dikelompokkan per proyek
 p atur 3,5,7-9 1   pindahkan jadwal ke proyek no 1
 p ganti 1 Kebun Cabai   ganti nama (nama yang sudah ada = digabung)
 Tambah (t): proyek ditanya tepat setelah judul.
 Tag @1 di judul = proyek nomor 1, @Kebun_Cabai = "Kebun Cabai".
 Jadwal baru / bulk tanpa proyek langsung diingatkan.
"""



# ======================================================================
# == PATCH proyek-besar v1 ==
# Nama proyek dicetak BESAR di paling atas kertas tiap jadwal.
# ======================================================================
PROYEK_BESAR = True          # False = kembali seperti semula ("Proyek :" di bawah jam)

_teks_item_v2 = teks_item


def teks_item(k, ulang=False):
    out = _teks_item_v2(k, ulang)
    nama = (kol(k, "proyek") or "").strip()
    if not (PROYEK_BESAR and nama):
        return out
    # baris "Proyek : ..." (dan sambungannya) dibuang, karena sudah besar di atas
    bersih, buang = [], False
    for b in out:
        if b.startswith("Proyek : "):
            buang = True
            continue
        if buang and b.startswith(" " * 9):
            continue
        buang = False
        bersih.append(b)
    teks = nama.upper()
    kepala = teks_besar(teks, "2x2" if len(teks) <= LEBAR // 2 else "1x2")
    kepala.append("=" * LEBAR)
    # ===== / NAMA PROYEK / ===== / (TERLEWAT) / ID / JUDUL ...
    return bersih[:1] + kepala + bersih[1:]


# ===== PATCH v4 (dokumentasi runtut + nominal 3 digit) : MULAI =====
# ----------------------------------------------------------------------
# 1. NOMINAL: angka polos 3 digit ikut dijumlah, lokasi bebas dalam baris
# ----------------------------------------------------------------------
MIN_DIGIT_POLOS = 3             # angka polos baru dijumlah jika >= segini digit
RENTANG_TAHUN = (2020, 2035)    # angka 4 digit di rentang ini dianggap tahun

# angka diikuti satuan ini = takaran/jumlah, BUKAN uang (500 gr, 250 ml, 100 pcs)
SATUAN_BUKAN_UANG = ("kg|gr|gram|g|ons|mg|ml|l|ltr|liter|cm|mm|m|km|watt|w|mah|gb|mb|"
                     "persen|hari|jam|menit|detik|orang|kali|pcs|pc|buah|biji|butir|lembar|"
                     "bungkus|bks|pak|sak|ikat|botol|kotak|karung|porsi|bulan|tahun|minggu")
POLA_SATUAN_SETELAH = re.compile(r"\s*(?:%|(?:" + SATUAN_BUKAN_UANG + r")\b)", re.I)
# angka sesudah penanda nomor (id 123, no. 305, lantai 120, #123) bukan uang
POLA_PENANDA_NOMOR = re.compile(
    r"(?:\b(?:id|no|nomor|lantai|lt|tgl|jl|rt|rw|blok|kamar)\.?\s*|#)$", re.I)

# Beda dari versi lama: ':' sebelum angka diizinkan ("harga:5000"),
# kecuali jam (07:30). Posisi awal / tengah / akhir baris sama-sama dikenali.
POLA_NOMINAL = re.compile(
    r"(?<![\w/.,-])(?<!\d:)"
    r"(?P<rp>rp\.?\s*)?"
    r"(?P<n>\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?)"
    r"(?P<sat>\s*(?:rb|ribu|jt|juta|k)\b)?"
    r"(?![\w/]|:\d)",
    re.I,
)


def hitung_nominal(teks):
    """-> (total, jumlah nominal yang dihitung)"""
    total, jumlah = 0.0, 0
    for baris in (teks or "").splitlines():
        if re.match(r"\s*(sub)?total\b", baris, re.I):
            continue
        for m in POLA_NOMINAL.finditer(baris):
            rp, angka = m.group("rp"), m.group("n")
            sat = (m.group("sat") or "").strip().lower()
            grup = POLA_GRUP.fullmatch(angka) is not None
            nilai = float(re.sub(r"[.,]", "", angka)) if grup else float(angka.replace(",", "."))
            if sat:
                nilai *= 1_000_000 if sat in ("jt", "juta") else 1000
            elif not (rp or grup):
                # ---- angka polos: banyak pengaman supaya bukan angka biasa ----
                if re.search(r"[.,]", angka):
                    continue                              # desimal: 1,5 / 2.5
                if len(angka) < MIN_DIGIT_POLOS or angka.startswith("0"):
                    continue                              # 1-2 digit / telepon
                if len(angka) == 4 and RENTANG_TAHUN[0] <= int(angka) <= RENTANG_TAHUN[1]:
                    continue                              # kemungkinan tahun
                if POLA_SATUAN_SETELAH.match(baris, m.end()):
                    continue                              # 500 gr, 250 ml, 100 pcs
                if POLA_PENANDA_NOMOR.search(baris[:m.start()]):
                    continue                              # id 123, no 305, #123
            if nilai <= 0:
                continue
            total += nilai
            jumlah += 1
    return int(round(total)), jumlah


# ----------------------------------------------------------------------
# 2. DOKUMENTASI: runtut, dipisah baris kosong per kategori perintah
# ----------------------------------------------------------------------
BANTUAN = """
BANTUAN JADWAL CETAK
(ketik huruf menu atau kata lengkapnya)

[1] SEHARI-HARI
 h        hari ini + terlewat (rinci)
 c        cetak ke RawBT (1x sehari)
 c 12     cetak satu ID saja
 cu       cetak ulang (pilih ID)
 cu 12    cetak ulang ID 12
 Aturan cetak:
  - 1 jadwal dicetak 1x per hari
  - terlewat ikut cetak tiap kelipatan
    4 hari (4, 8, 12, ...); di kertas
    ada tulisan besar TERLEWAT N HARI
  - c 12 boleh kapan saja
  - cu tidak kena aturan 1x/hari
  - terlewat > BATAS_TELAT_HARI hari
    (atas file) ditutup otomatis
  - tunda (12t) ke besok: besok tercetak
    sebagai jadwal hari itu

[2] KODE DI KERTAS (ketik di sini)
 12            SELESAI (+ catatan: 12 lunas)
 12 25rb       SELESAI jadwal nabung,
               nominal lain hari itu
 12t [N]       TUNDA N hari dari hari ini
               (bawaan 1)
 12m [N|HH:MM] MUNDUR N jam dari sekarang
               (bawaan 1) / ke jam tertentu
 12b           BATAL (hanya yang ini)
 12x           STOP seluruh seri

[3] AGENDA
 d        terlewat | hari ini | besok |
          minggu depan (lusa s/d H+7)
 d semua  semua jadwal per proyek
 r        jadwal berulang + kapan
          muncul berikutnya
 ID '-' = belum punya ID, baru dapat ID
 pada harinya. [Rp ...] = total isi.

[4] TAMBAH JADWAL
 t        dipandu (ditanya satu-satu;
          proyek ditanya setelah judul)
 Atau langsung ketik 1 baris, pisah #:
  Judul#isi#mulai#ulang#sampai#jam#proyek#nabung
 Urutan TETAP. Kolom kosong tetap
 ditulis tanda # nya.
 isi    : pisahkan baris dengan ;
 mulai  : h0 hari ini | h1 besok | h2...
          atau tanggal 10/3/26
          (kosong = hari ini)
 ulang  : h7 tiap 7 hari | M2 tiap 2 minggu
          b1 tiap bulan | t1 tiap tahun
          sen,rab = nama hari
          (kosong = sekali)
 sampai : tanggal berakhir, mis. 10/3/27
          (kosong = tanpa akhir)
 jam    : 07:30 (kosong = 08:00)
 proyek : nama / nomor proyek (_ = spasi)
 nabung : Nama:nominal, mis. Andri:20rb
 Tag di judul: @Proyek  $Nama:20rb
 PERHATIAN:
  - jangan tulis ## setelah judul kalau
    isi mau diisi: isi bisa masuk kolom
    mulai (error 'Mulai ... tidak dikenal')
  - h10 di kolom ULANG = tiap 10 hari
  - h10 di kolom MULAI = 10 hari lagi
 Contoh:
  Bayar listrik#lunas sebelum tgl 20#h0#b1
  Belanja#gula 15rb; telur 28rb#h0
  Siram kebun##h0#h1
  Rapat tim#ruang A#h1#sen,rab#10/3/27#09:00
  Pepes Tahu#tahu 9000;jamur 3000#h0#h10###Lauk Pauk

[5] BULK (b) - banyak jadwal sekaligus
 1 baris = 1 jadwal, format sama dengan
 TAMBAH JADWAL di atas.
 Menu : ketik b, tempel baris, akhiri
        baris kosong / ketik selesai.
 File : python jadwal.py bulk file.txt
        python jadwal.py bulk < file.txt
 Aturan:
  - baris awali # = komentar (dilewati)
  - baris kosong dilewati
  - baris dobel otomatis dilewati
  - baris terakhir file harus diakhiri Enter
 Kalau ditolak, cek:
  1. jumlah # tiap baris (jangan ##)
  2. kolom 3 (mulai) harus h0/h1/tanggal
  3. kolom 4 (ulang): h10 = tiap 10 hari
 Salah masuk?
  ub          batalkan bulk TERAKHIR
  ub list     daftar batch
  ub 3        batalkan batch no 3
  ub id 40-70 hapus rentang no jadwal
 Selalu tampil daftar + konfirmasi y/n.

[6] UBAH & KELOLA JADWAL
 u [no]   ubah jadwal. Pilih nomor:
          1 judul | 2 jam | 3 mulai
          4 ulang | 5 akhir | 6 isi
          7 proyek | 8 nabung
          9 aktifkan lagi (jika berhenti)
          Bisa beberapa kali berturut-turut,
          Enter kosong = selesai.
 i [no]   lihat / ganti / tambah /
          kosongkan isi (catatan)
 s [no]   stop jadwal (riwayat tetap)
 k [no]   hapus TOTAL + riwayat (y/n)
 Ubah mulai/ulang/akhir: kemunculan
 menunggu yang tak cocok dibatalkan,
 jadwal dihitung ulang dari hari ini.
 Ubah jam: kemunculan menunggu yang belum
 digeser ikut jam baru.
 Tanpa nomor: daftar tampil lalu ditanya.

[7] ISI JADWAL & TOTAL OTOMATIS
 Isi: Enter = baris baru, baris kosong =
 selesai (lewat t atau i).
 DIJUMLAH:
  Rp5000, Rp 5.000, 5.000
  15rb, 15 ribu, 15k, 1,5jt, 2 juta
  angka polos 3 digit ke atas:
  500, 5000, 150000
  Posisi bebas, awal/tengah/akhir baris:
   baterai 1 pcs 5000
   5000 baterai
   harga:5000
   tahu 2 bungkus 9000
 TIDAK DIJUMLAH:
  1-2 digit: 3, 2 kali, lantai 12
  tahun 2020-2035 (RENTANG_TAHUN)
  jam 07:30, tanggal 10/3/26, pecahan 1/4
  desimal tanpa rb/jt: 1,5 | 2.5
  nomor telepon / angka berawalan 0
  angka + satuan: 500 gr, 250 ml,
  2 kg, 100 pcs, 10 bungkus
  angka setelah id/no/lantai/tgl/#
  baris yang diawali 'total'
 Tips: harga yang mirip tahun/bentrok
 (mis. 2025) tulis 2025rb atau Rp2025.
 Total tampil di layar dan di kertas.
 Tiap baris di kertas diberi tanda depan
 (PENANDA_ISI di atas file); penanda yang
 diketik sendiri (-, *, 1.) dipakai apa adanya.

[8] LAPORAN
 l [no]        laporan per jadwal
 l 3 cetak     cetak laporan jadwal 3
 l cetak       cetak semua
 e [N]         jadwal selesai/berhenti +
               N kejadian selesai terakhir
               (bawaan 15)
 y [no] [tgl]  daur ulang: salin jadwal lama
               jadi jadwal baru (riwayat lama
               tetap). y 7 b = mulai besok
 y             tampil daftar selesai/berhenti
               lalu tanya nomor

[9] PROYEK (p)
 p              daftar proyek (jadwal,
                aktif, menunggu, selesai)
 p 1 / p Rumah  ISI proyek: perlu dikerjakan,
                akan datang, berulang, sekali,
                selesai + isi catatan
 p 1 lap        laporan ringkas
 p 1 cetak      cetak ke RawBT
 p 0            jadwal tanpa proyek
 pd             semua jadwal per proyek
 p atur 3,5,7-9 1   pindahkan jadwal ke
                    proyek no 1
 p atur 3 -     lepas proyek
 p ganti 1 Kebun Cabai
                ganti nama (nama yang sudah
                ada = digabung)
 Tag @1 di judul = proyek nomor 1,
 @Kebun_Cabai = 'Kebun Cabai'.
 Ketik ID (12) jadwal berproyek: langsung
 tampil ringkasan proyeknya.
 Jadwal baru / bulk tanpa proyek langsung
 diingatkan.

[10] TABUNGAN (tb)
 Jadwal nabung = jadwal biasa + nama
 tabungan + nominal setor. Buat lewat t,
 atau:
  Nabung harian $Andri:20rb##h0#h1
  Nabung umroh $Dana_Umroh:50rb##h0#b1
 (_ = spasi)
 12            SELESAI + setoran masuk
 12 25rb       nominal lain hari itu
               (nominal 0 = wajib ditulis)
 12b / 12t     tidak menambah tabungan
 tb            ringkasan semua nama + total
 tb Andri / tb 1   rinci: saldo, per bulan,
                   jadwal, riwayat
 tb Andri cetak    cetak laporan
 tb setor Andri 50rb [ket]  setor luar jadwal
 tb tarik Andri 20rb [ket]  ambil tabungan
 tb hapus 31   hapus transaksi no 31
 Setoran tetap tersimpan walau jadwalnya
 dihapus.

[11] LAINNYA
 m        menu | ?  bantuan | q  keluar
 Enter kosong = tampilkan menu.
 u, i, s, k, l boleh diikuti nomor:
  u 3 | i 3 | s 3 | k 3 | l 3 cetak
 Di terminal (alias):
  python jadwal.py cetak
  python jadwal.py 'Nabung $Andri:20rb##h0#h1'
 Tanda $ di terminal wajib dalam kutip
 tunggal.
"""
# ===== PATCH v4 : AKHIR =====

if __name__ == "__main__":
    main()
