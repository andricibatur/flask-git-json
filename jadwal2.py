#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JADWAL2 - dasbor web (Flask) untuk database jadwal.py

Pasang : pip install flask
Jalan  : python jadwal2.py                 -> buka http://127.0.0.1:5055
         python jadwal2.py --host 0.0.0.0  -> bisa dibuka dari HP/komputer lain
Syarat : jadwal2.py satu folder dengan jadwal.py, atau tunjuk lewat
         JADWAL_PY=/path/jadwal.py  (database ikut JADWAL_DB seperti jadwal.py)
Opsi   : JADWAL_PASS=rahasia  -> minta kata sandi (username bebas)

Aturan jadwal (pengulangan, terlewat, kelipatan 4 hari, hitung nominal, dsb)
DIPINJAM langsung dari jadwal.py, jadi dasbor dan CLI selalu sepakat.
Perubahan berbahaya (hapus, perbaikan massal, SQL tulis) otomatis membuat
cadangan jadwal.db.bak-TANGGAL (10 terakhir disimpan).
"""
import argparse
import contextlib
import functools
import glob
import importlib.util
import io
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta

from flask import Flask, Response, jsonify, request, send_file

# ---------------------------------------------------------- muat jadwal.py
_dir = os.path.dirname(os.path.abspath(__file__))
_path = os.environ.get("JADWAL_PY", os.path.join(_dir, "jadwal.py"))
if not os.path.exists(_path):
    sys.exit(f"jadwal.py tidak ditemukan di {_path}\nTaruh jadwal2.py satu folder dengan jadwal.py, atau set JADWAL_PY.")
_spec = importlib.util.spec_from_file_location("jadwal", _path)
J = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(J)

app = Flask(__name__)
TIPE = ("sekali", "harian", "mingguan", "bulanan", "nbulan", "tahunan", "interval")
STATUS = ("menunggu", "selesai", "batal", "terlewat")
JAMRE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
TULIS = re.compile(r"\b(insert|update|delete|drop|alter|create|replace|vacuum|attach|detach|reindex)\b", re.I)


# ------------------------------------------------------------------ dasar
def api(fn):
    @functools.wraps(fn)
    def w(*a, **k):
        c = J.koneksi()
        try:
            r = fn(c, *a, **k)
            return jsonify(r if isinstance(r, dict) else {"ok": True, "data": r})
        except ValueError as e:
            c.rollback()
            return jsonify(ok=False, pesan=str(e)), 400
        except Exception as e:
            c.rollback()
            return jsonify(ok=False, pesan=f"{type(e).__name__}: {e}"), 500
        finally:
            c.close()
    return w


def tangkap(fn, *a, **k):
    """Jalankan fungsi jadwal.py yang print() -> (hasil, teks yang dicetak)."""
    b = io.StringIO()
    with contextlib.redirect_stdout(b):
        r = fn(*a, **k)
    return r, b.getvalue().strip()


def aman(fn, *a, d="?"):
    try:
        return fn(*a)
    except Exception:
        return d


def backup():
    dst = f"{J.DB}.bak-{datetime.now():%Y%m%d-%H%M%S}"
    s, d = sqlite3.connect(J.DB), sqlite3.connect(dst)
    s.backup(d)
    d.close()
    s.close()
    for f in sorted(glob.glob(J.DB + ".bak-*"))[:-10]:
        os.remove(f)
    return dst


def rapikan(teks):
    return "\n".join(l.strip() for l in str(teks or "").splitlines() if l.strip())


def valid(j):
    """Daftar kesalahan sebuah jadwal (kosong = baik)."""
    e = []
    if not str(j.get("judul") or "").strip():
        e.append("judul kosong")
    if not JAMRE.fullmatch(str(j.get("jam") or "")):
        e.append("jam harus HH:MM")
    t, p = j.get("tipe"), str(j.get("param") or "")
    ok = {
        "sekali": lambda: True, "harian": lambda: True,
        "mingguan": lambda: re.fullmatch(r"[0-6](,[0-6])*", p),
        "bulanan": lambda: p.isdigit() and 1 <= int(p) <= 31,
        "nbulan": lambda: re.fullmatch(r"[1-9]\d*,([1-9]|[12]\d|3[01])", p),
        "interval": lambda: p.isdigit() and int(p) >= 1,
        "tahunan": lambda: p == "" or (p.isdigit() and int(p) >= 1),
    }
    if t not in ok:
        e.append(f"tipe '{t}' tidak dikenal")
    elif not ok[t]():
        e.append(f"param '{p}' tidak cocok untuk tipe {t}")
    tg = {}
    for k in ("mulai", "akhir"):
        v = j.get(k)
        if v:
            try:
                tg[k] = date.fromisoformat(v)
            except Exception:
                e.append(f"{k} bukan tanggal YYYY-MM-DD")
        elif k == "mulai":
            e.append("mulai kosong")
    if len(tg) == 2 and tg["akhir"] < tg["mulai"]:
        e.append("akhir sebelum mulai")
    return e


def perkaya(k):
    d = dict(k)
    menunggu = d["status"] == "menunggu"
    d["telat"] = aman(J.hari_telat, d, d=0) if menunggu else 0
    d["tercetak"] = menunggu and d.get("dicetak_tgl") == J.hari_ini().isoformat()
    t, n = J.hitung_nominal(d.get("catatan") or "")
    d["total"] = t if n else None
    return d


# ------------------------------------------------------------- pemeriksaan
def cek(c):
    hi = J.hari_ini().isoformat()
    batas = (J.hari_ini() - timedelta(days=J.BATAS_TELAT_HARI)).isoformat()
    out = []

    def ids(sql, a=()):
        return [r[0] for r in c.execute(sql, a)]

    def tambah(judul, tingkat, daftar, saran, kode=None, label=None):
        if daftar:
            out.append(dict(judul=judul, tingkat=tingkat, jumlah=len(daftar), contoh=daftar[:12],
                            saran=saran, perbaiki=kode, label=label))

    tambah("Kejadian tanpa jadwal induk", "error",
           ids("SELECT id FROM kejadian WHERE jadwal_id NOT IN (SELECT id FROM jadwal)"),
           "Sisa jadwal yang dihapus manual. Aman dibuang.", "hapus_yatim", "Hapus yatim")
    tambah("Log tanpa jadwal induk", "warn",
           ids("SELECT id FROM log WHERE jadwal_id NOT IN (SELECT id FROM jadwal)"),
           "Riwayat jadwal yang sudah dihapus.", "hapus_yatim", "Hapus yatim")
    tambah("Kejadian ganda (jadwal dan tanggal asal sama)", "error",
           ids("""SELECT k.id FROM kejadian k WHERE k.id > (SELECT MIN(id) FROM kejadian
                  WHERE jadwal_id=k.jadwal_id AND tgl_asal=k.tgl_asal)"""),
           "Bisa membuat cetakan dobel. Yang berstatus menunggu dan bukan ID terkecil dihapus.",
           "hapus_duplikat", "Hapus ganda")
    tambah("Menunggu, tapi jadwalnya sudah berhenti", "warn",
           ids("""SELECT id FROM kejadian WHERE status='menunggu'
                  AND jadwal_id IN (SELECT id FROM jadwal WHERE aktif=0)"""),
           "Akan terus muncul di daftar dan cetakan.", "batalkan_mati", "Batalkan")
    tambah(f"Menunggu lebih dari {J.BATAS_TELAT_HARI} hari", "warn",
           ids("SELECT id FROM kejadian WHERE status='menunggu' AND tgl < ?", (batas,)),
           "Seharusnya sudah ditutup 'terlewat' otomatis oleh jadwal.py.", "sinkron", "Sinkron")
    tambah("Jadwal aktif belum disinkronkan hari ini", "warn",
           ids("SELECT id FROM jadwal WHERE aktif=1 AND (terakhir IS NULL OR terakhir < ?)", (hi,)),
           "Jalankan jadwal.py sekali atau tekan Sinkron.", "sinkron", "Sinkron")
    tambah("Penanda 'terakhir' di masa depan", "error",
           ids("SELECT id FROM jadwal WHERE terakhir > ?", (hi,)),
           "Kejadian baru tidak akan muncul sampai tanggalnya tiba.", "setel_terakhir", "Setel ke hari ini")
    tambah("Tanggal cetak di masa depan", "warn",
           ids("SELECT id FROM kejadian WHERE dicetak_tgl > ?", (hi,)),
           "Jadwal ini dianggap sudah dicetak hari ini.", "reset_cetak_depan", "Kosongkan")
    tambah("Jadwal aktif tanpa proyek", "warn",
           ids("SELECT id FROM jadwal WHERE aktif=1 AND COALESCE(proyek, '') = ''"),
           "Setiap jadwal sebaiknya punya induk proyek. Pasang di tab Proyek.")
    tambah("Status kejadian tidak dikenal", "error",
           ids("SELECT id FROM kejadian WHERE status NOT IN ('menunggu','selesai','batal','terlewat')"),
           "Ubah lewat tab Kejadian.")
    salah = [j["id"] for j in c.execute("SELECT * FROM jadwal") if valid(dict(j))]
    tambah("Jadwal berisi data tidak valid", "error", salah, "Buka di tab Jadwal, lihat tanda merahnya, lalu perbaiki.")
    kj = []
    for k in c.execute("SELECT id,tgl,tgl_asal,jam FROM kejadian"):
        try:
            date.fromisoformat(k["tgl"])
            date.fromisoformat(k["tgl_asal"])
            if not JAMRE.fullmatch(k["jam"] or ""):
                raise ValueError
        except Exception:
            kj.append(k["id"])
    tambah("Kejadian dengan tanggal/jam rusak", "error", kj, "Koreksi lewat tab Kejadian.")
    out.sort(key=lambda x: x["tingkat"] != "error")
    return out


def perbaiki(c, kode):
    hi, now = J.hari_ini().isoformat(), J.sekarang()
    backup()
    if kode == "hapus_yatim":
        n = c.execute("DELETE FROM kejadian WHERE jadwal_id NOT IN (SELECT id FROM jadwal)").rowcount
        n += c.execute("DELETE FROM log WHERE jadwal_id NOT IN (SELECT id FROM jadwal)").rowcount
    elif kode == "hapus_duplikat":
        n = c.execute("""DELETE FROM kejadian WHERE status='menunggu' AND id IN (
                           SELECT k.id FROM kejadian k WHERE k.id > (SELECT MIN(id) FROM kejadian
                           WHERE jadwal_id=k.jadwal_id AND tgl_asal=k.tgl_asal))""").rowcount
    elif kode == "batalkan_mati":
        n = c.execute("""UPDATE kejadian SET status='batal', ditutup=? WHERE status='menunggu'
                         AND jadwal_id IN (SELECT id FROM jadwal WHERE aktif=0)""", (now,)).rowcount
    elif kode == "sinkron":
        J.sinkron(c)
        n = 0
    elif kode == "setel_terakhir":
        n = c.execute("UPDATE jadwal SET terakhir=? WHERE terakhir>?", (hi, hi)).rowcount
    elif kode == "reset_cetak_depan":
        n = c.execute("UPDATE kejadian SET dicetak_tgl=NULL WHERE dicetak_tgl>?", (hi,)).rowcount
    else:
        raise ValueError("Kode perbaikan tidak dikenal.")
    c.commit()
    return {"ok": True, "pesan": f"Selesai ({n} baris diubah). Cadangan dibuat."}


# --------------------------------------------------------------------- API
@app.before_request
def sandi():
    pw = os.environ.get("JADWAL_PASS")
    if pw:
        a = request.authorization
        if not a or a.password != pw:
            return Response("Masuk dulu", 401, {"WWW-Authenticate": 'Basic realm="jadwal"'})


@app.route("/api/ringkas")
@api
def a_ringkas(c):
    hi = J.hari_ini().isoformat()
    q1 = lambda s, a=(): c.execute(s, a).fetchone()[0]
    ant = [perkaya(k) for k in J.antrean(c)]
    st = dict(
        aktif=q1("SELECT COUNT(*) FROM jadwal WHERE aktif=1"),
        berhenti=q1("SELECT COUNT(*) FROM jadwal WHERE aktif=0"),
        kejadian=q1("SELECT COUNT(*) FROM kejadian"),
        selesai=q1("SELECT COUNT(*) FROM kejadian WHERE status='selesai'"),
        hari_ini=sum(1 for x in ant if not x["telat"]),
        terlewat=sum(1 for x in ant if x["telat"]),
        tercetak=q1("SELECT COUNT(*) FROM kejadian WHERE dicetak_tgl=?", (hi,)),
    )
    return {"ok": True, "st": st, "ant": ant, "cek": cek(c), "hari": J.fmt_tgl_panjang(J.hari_ini()),
            "db": {"path": J.DB, "kb": round(os.path.getsize(J.DB) / 1024, 1),
                   "ubah": datetime.fromtimestamp(os.path.getmtime(J.DB)).strftime("%d/%m %H:%M")}}


@app.route("/api/jadwal")
@api
def a_jadwal(c):
    out = []
    for j in c.execute("SELECT * FROM jadwal ORDER BY aktif DESC, id").fetchall():
        d = dict(j)
        d["st"] = J.hitung(c, j["id"])
        d["ulang"] = aman(J.ulang_teks, d)
        d["masalah"] = valid(d)
        nx = aman(J.berikutnya, d, d=None) if d["aktif"] and not d["masalah"] else None
        d["berikut"] = nx.isoformat() if nx else None
        t, n = J.hitung_nominal(d["catatan"] or "")
        d["total"] = t if n else None
        out.append(d)
    return {"ok": True, "data": out, "proyek": daftar_proyek(c)}


@app.route("/api/jadwal/simpan", methods=["POST"])
@api
def a_simpan(c):
    d = request.get_json(force=True)
    d["judul"], d["param"] = str(d.get("judul") or "").strip(), str(d.get("param") or "").strip()
    d["jam"] = str(d.get("jam") or "").strip()
    d["catatan"] = rapikan(d.get("catatan"))
    d["akhir"] = None if d.get("tipe") == "sekali" else (d.get("akhir") or None)
    e = valid(d)
    if e:
        raise ValueError("; ".join(e))
    d["proyek"] = nama_proyek(c, d.get("proyek"))
    jid = d.get("id")
    if jid:
        lama = c.execute("SELECT * FROM jadwal WHERE id=?", (jid,)).fetchone()
        if not lama:
            raise ValueError("Jadwal tidak ditemukan.")
        c.execute("UPDATE jadwal SET judul=?,catatan=?,jam=?,tipe=?,param=?,mulai=?,akhir=?,proyek=? WHERE id=?",
                  (d["judul"], d["catatan"], d["jam"], d["tipe"], d["param"], d["mulai"], d["akhir"], d["proyek"], jid))
        if lama["jam"] != d["jam"]:
            c.execute("UPDATE kejadian SET jam=? WHERE jadwal_id=? AND status='menunggu' AND jam=? AND tgl=tgl_asal",
                      (d["jam"], jid, lama["jam"]))
        J.catat(c, jid, None, "ubah", "via dasbor" + ("" if (J.kol(lama, "proyek") or "") == d["proyek"] else f"; proyek: {J.kol(lama, 'proyek') or '-'} -> {d['proyek']}"))
        c.commit()
        J.terapkan_aturan_baru(c, jid)
        return {"ok": True, "pesan": f"Jadwal #{jid} disimpan."}
    akhir = date.fromisoformat(d["akhir"]) if d["akhir"] else None
    nid, _ = tangkap(J.simpan_jadwal, c, d["judul"], d["catatan"], d["jam"],
                     date.fromisoformat(d["mulai"]), d["tipe"], d["param"], akhir, proyek=d["proyek"])
    return {"ok": True, "pesan": f"Jadwal #{nid} dibuat."}


@app.route("/api/jadwal/<int:jid>/<aksi>", methods=["POST"])
@api
def a_jadwal_aksi(c, jid, aksi):
    if not c.execute("SELECT 1 FROM jadwal WHERE id=?", (jid,)).fetchone():
        raise ValueError("Jadwal tidak ditemukan.")
    if aksi == "stop":
        J.hentikan(c, jid, "via dasbor")
        c.commit()
        return {"ok": True, "pesan": f"Jadwal #{jid} dihentikan."}
    if aksi == "aktif":
        c.execute("UPDATE jadwal SET aktif=1 WHERE id=?", (jid,))
        J.catat(c, jid, None, "aktif", "via dasbor")
        c.commit()
        J.terapkan_aturan_baru(c, jid)
        return {"ok": True, "pesan": f"Jadwal #{jid} aktif lagi."}
    if aksi == "hapus":
        backup()
        for t in ("log", "kejadian"):
            c.execute(f"DELETE FROM {t} WHERE jadwal_id=?", (jid,))
        c.execute("DELETE FROM jadwal WHERE id=?", (jid,))
        c.commit()
        return {"ok": True, "pesan": f"Jadwal #{jid} dan riwayatnya dihapus. Cadangan dibuat."}
    raise ValueError("Aksi tidak dikenal.")


@app.route("/api/kejadian")
@api
def a_kejadian(c):
    q, w, a = request.args, [], []
    for kol, op in (("status", "k.status=?"), ("jid", "k.jadwal_id=?"), ("dari", "k.tgl>=?"), ("sampai", "k.tgl<=?")):
        if q.get(kol):
            w.append(op)
            a.append(q[kol])
    if q.get("proyek"):
        w.append("COALESCE(j.proyek, '') = ? COLLATE NOCASE")
        a.append("" if q["proyek"] == "__" else q["proyek"])
    if q.get("q"):
        w.append("(j.judul LIKE ? OR j.catatan LIKE ?)")
        a += [f"%{q['q']}%"] * 2
    sql = f"""SELECT k.*, j.judul, j.catatan, j.tipe, j.param, j.proyek, j.nabung, j.setor FROM kejadian k
              LEFT JOIN jadwal j ON j.id=k.jadwal_id {'WHERE ' + ' AND '.join(w) if w else ''}
              ORDER BY k.tgl DESC, k.jam DESC, k.id DESC LIMIT ?"""
    rows = [perkaya(k) for k in c.execute(sql, a + [min(int(q.get("limit") or 200), 1000)])]
    return {"ok": True, "data": rows}


@app.route("/api/kejadian/<int:kid>/<aksi>", methods=["POST"])
@api
def a_kej_aksi(c, kid, aksi):
    d = request.get_json(silent=True) or {}
    k = c.execute("SELECT * FROM kejadian WHERE id=?", (kid,)).fetchone()
    if not k:
        raise ValueError("Kejadian tidak ditemukan.")
    kode = {"selesai": "", "tunda": "t", "mundur": "m", "batal": "b", "stopseri": "x"}
    if aksi in kode:                                  # aturan sama persis dengan kode di kertas
        kata = [f"{kid}{kode[aksi]}"]
        n = str(d.get("n") or "").strip()
        if n:
            if not re.fullmatch(r"[\d.,:]+", n):
                raise ValueError("Isi angka (mis. 2) atau jam (mis. 07:30).")
            kata.append(n)
        kata += str(d.get("catatan") or "").split()
        _, out = tangkap(J.proses, c, kata)
        return {"ok": True, "pesan": out or "Selesai."}
    if aksi == "koreksi":                             # ubah langsung tanpa aturan
        st, tgl, jam = d.get("status"), d.get("tgl"), d.get("jam")
        if st not in STATUS:
            raise ValueError("Status tidak dikenal.")
        date.fromisoformat(tgl or "")
        if not JAMRE.fullmatch(jam or ""):
            raise ValueError("Jam harus HH:MM.")
        tutup = None if st == "menunggu" else (k["ditutup"] or J.sekarang())
        c.execute("UPDATE kejadian SET status=?, tgl=?, jam=?, ditutup=? WHERE id=?", (st, tgl, jam, tutup, kid))
        if d.get("reset_cetak"):
            c.execute("UPDATE kejadian SET dicetak_tgl=NULL WHERE id=?", (kid,))
        J.catat(c, k["jadwal_id"], kid, "koreksi",
                f"via dasbor: {k['status']}->{st}; {k['tgl']} {k['jam']} -> {tgl} {jam}")
        c.commit()
        return {"ok": True, "pesan": f"ID {kid} dikoreksi."}
    if aksi == "hapus":
        backup()
        c.execute("DELETE FROM kejadian WHERE id=?", (kid,))
        J.catat(c, k["jadwal_id"], kid, "hapus", "kejadian dihapus via dasbor")
        c.commit()
        return {"ok": True, "pesan": f"ID {kid} dihapus. Cadangan dibuat."}
    if aksi == "kertas":                              # pratinjau persis seperti di RawBT
        kk = c.execute("""SELECT k.*, j.judul, j.catatan, j.tipe, j.param, j.proyek, j.nabung, j.setor FROM kejadian k
                          JOIN jadwal j ON j.id=k.jadwal_id WHERE k.id=?""", (kid,)).fetchone()
        if not kk:
            raise ValueError("Jadwal induk tidak ada.")
        teks = J.ascii_aman("\n".join(J.teks_item(kk)))
        return {"ok": True, "teks": re.sub(r"\x1b@|\x1b[Ea].|\x1d!.", "", teks, flags=re.S)}
    raise ValueError("Aksi tidak dikenal.")


@app.route("/api/log")
@api
def a_log(c):
    q, w, a = request.args, [], []
    if q.get("jid"):
        w.append("l.jadwal_id=?")
        a.append(q["jid"])
    if q.get("q"):
        w.append("(l.aksi LIKE ? OR l.detail LIKE ?)")
        a += [f"%{q['q']}%"] * 2
    sql = f"""SELECT l.*, j.judul FROM log l LEFT JOIN jadwal j ON j.id=l.jadwal_id
              {'WHERE ' + ' AND '.join(w) if w else ''} ORDER BY l.id DESC LIMIT ?"""
    return {"ok": True, "data": [dict(r) for r in c.execute(sql, a + [min(int(q.get("limit") or 300), 2000)])]}


@app.route("/api/sinkron", methods=["POST"])
@api
def a_sinkron(c):
    J.sinkron(c)
    return {"ok": True, "pesan": "Sinkron selesai."}


@app.route("/api/perbaiki", methods=["POST"])
@api
def a_perbaiki(c):
    return perbaiki(c, (request.get_json(force=True) or {}).get("kode"))


@app.route("/api/sql", methods=["POST"])
@api
def a_sql(c):
    d = request.get_json(force=True)
    s = (d.get("sql") or "").strip().rstrip(";")
    if not s:
        raise ValueError("Perintah SQL kosong.")
    ubah = bool(TULIS.search(s)) or not re.match(r"(select|with|explain|pragma)\b", s, re.I)
    if ubah:
        if not d.get("tulis"):
            raise ValueError("Perintah ini mengubah data. Centang 'izinkan ubah data' dulu.")
        backup()
    cur = c.execute(s)
    if cur.description:
        return {"ok": True, "kolom": [x[0] for x in cur.description], "baris": [list(r) for r in cur.fetchmany(500)]}
    c.commit()
    return {"ok": True, "pesan": f"Selesai ({cur.rowcount} baris). Cadangan dibuat."}


# == PATCH jadwal2 proyek ==
def daftar_proyek(c):
    """Semua proyek + statistik. nama '' = tanpa proyek (no 0)."""
    kerja = {}
    for k in J.antrean(c):
        n = (J.kol(k, "proyek") or "").lower()
        kerja[n] = kerja.get(n, 0) + 1
    nama2 = J.daftar_nama(c, "proyek")
    if c.execute("SELECT 1 FROM jadwal WHERE COALESCE(proyek, '') = ''").fetchone():
        nama2 = nama2 + [""]
    out = []
    for i, n in enumerate(nama2, 1):
        js, st = J.stat_proyek(c, n)
        out.append(dict(no=i if n else 0, nama=n, jadwal=len(js),
                        aktif=sum(1 for j in js if j["aktif"]), kerja=kerja.get(n.lower(), 0),
                        menunggu=st["menunggu"], selesai=st["selesai"], terlewat=st["terlewat"],
                        batal=st["batal"], bulan=st["bulan"], tingkat=J.tingkat_teks(st)))
    return out


def nama_proyek(c, teks):
    pr = re.sub(r"\s+", " ", str(teks or "").replace("_", " ")).strip()
    if not pr or pr in ("-", "0"):
        raise ValueError("Proyek wajib diisi (setiap jadwal harus punya induk proyek).")
    return J.pilih_nama(c, "proyek", pr)


@app.route("/api/proyek")
@api
def a_proyek(c):
    return {"ok": True, "data": daftar_proyek(c)}


@app.route("/api/proyek/atur", methods=["POST"])
@api
def a_proyek_atur(c):
    d = request.get_json(force=True) or {}
    ids = re.sub(r"\s+", "", str(d.get("ids") or ""))
    if not re.fullmatch(r"\d+(-\d+)?(,\d+(-\d+)?)*", ids):
        raise ValueError("Nomor jadwal tidak dikenal. Contoh: 3,5,7-9")
    nama = nama_proyek(c, d.get("proyek"))
    _, out = tangkap(J.atur_proyek, c, [ids] + nama.split())
    return {"ok": True, "pesan": out.splitlines()[0] if out else "Selesai."}


@app.route("/api/proyek/ganti", methods=["POST"])
@api
def a_proyek_ganti(c):
    d = request.get_json(force=True) or {}
    lama = str(d.get("lama") or "").strip()
    if not lama:
        raise ValueError("Proyek lama tidak ada.")
    baru = nama_proyek(c, d.get("baru"))
    ids = [r[0] for r in c.execute("SELECT id FROM jadwal WHERE proyek = ? COLLATE NOCASE", (lama,))]
    if not ids:
        raise ValueError(f"Proyek '{lama}' tidak ditemukan.")
    for jid in ids:
        J.catat(c, jid, None, "ubah", f"proyek: {lama} -> {baru} (via dasbor)")
    c.execute("UPDATE jadwal SET proyek=? WHERE proyek = ? COLLATE NOCASE", (baru, lama))
    c.execute("UPDATE tabungan SET proyek=? WHERE proyek = ? COLLATE NOCASE", (baru, lama))
    c.commit()
    return {"ok": True, "pesan": f"{len(ids)} jadwal pindah ke proyek {baru}."}


@app.route("/api/backup")
def a_backup():
    p = backup()
    return send_file(p, as_attachment=True, download_name=os.path.basename(p))


@app.route("/")
def index():
    return Response(HTML, mimetype="text/html")


# -------------------------------------------------------------------- UI
HTML = r"""<!doctype html>
<html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Jadwal2 - Dasbor</title>
<style>
:root{--bg:#eef2f1;--card:#fff;--ink:#16262b;--mut:#5d6f74;--line:#d3dcda;--ac:#0b6b5d;--acs:#d9efea;--warn:#8a5206;--warns:#fdf0d5;--err:#b3261e;--errs:#fbe3e0;--ok:#1f7a3d}
@media(prefers-color-scheme:dark){:root{--bg:#10191c;--card:#18262a;--ink:#e4eeec;--mut:#93a8ac;--line:#2b3d42;--ac:#47c2ad;--acs:#17403a;--warn:#e9b15a;--warns:#3b2e12;--err:#ff8a80;--errs:#40201d;--ok:#6fd08c}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{padding:14px 16px 4px;display:flex;flex-wrap:wrap;gap:8px;align-items:baseline;justify-content:space-between}
h1{margin:0;font-size:20px;letter-spacing:-.01em}h3{margin:0 0 10px}h2{font-size:16px;margin:18px 0 8px}
.mut{color:var(--mut);font-size:13px}.id{font-family:ui-monospace,Menlo,Consolas,monospace;color:var(--mut)}
nav{position:sticky;top:0;z-index:5;background:var(--bg);display:flex;gap:2px;overflow-x:auto;padding:6px 12px;border-bottom:1px solid var(--line)}
.tab{border:0;background:none;color:var(--mut);padding:8px 14px;border-radius:8px;font:inherit;cursor:pointer;white-space:nowrap}
.tab.on{background:var(--ac);color:#fff}
main{padding:12px;max-width:1100px;margin:0 auto}
button,select,input,textarea{font:inherit;color:inherit}
button{border:1px solid var(--line);background:var(--card);padding:6px 11px;border-radius:8px;cursor:pointer}
button:hover{border-color:var(--ac)}button.p{background:var(--ac);color:#fff;border-color:var(--ac)}button.d{color:var(--err);border-color:var(--err)}
input,select,textarea{width:100%;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:7px 9px}
label{display:block;margin:8px 0;font-size:13px;color:var(--mut)}label input,label select,label textarea{margin-top:3px;color:var(--ink);font-size:15px}
.bar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}.bar input,.bar select{width:auto;flex:1 1 130px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}.tile b{display:block;font-size:26px;line-height:1.1}
.tile.bad b{color:var(--err)}
.wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;min-width:640px}th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{font-size:12px;color:var(--mut);font-weight:600}tr:last-child td{border-bottom:0}tbody tr[onclick]{cursor:pointer}tbody tr[onclick]:hover{background:var(--acs)}
.cat{white-space:pre-line;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;max-width:420px}
tr.grp td{background:var(--acs);color:var(--ac);font-weight:600}.aks{white-space:nowrap}.aks button{margin-right:4px}
.badge{display:inline-block;font-size:12px;padding:1px 8px;border-radius:99px;background:var(--acs);color:var(--ac)}
.badge.err,.s-terlewat{background:var(--errs);color:var(--err)}.badge.warn,.s-batal{background:var(--warns);color:var(--warn)}.s-selesai{background:var(--acs);color:var(--ok)}.s-menunggu{background:var(--line);color:var(--ink)}
.cek{display:flex;gap:10px;justify-content:space-between;align-items:center;background:var(--card);border:1px solid var(--line);border-left:4px solid var(--warn);border-radius:8px;padding:9px 12px;margin-bottom:8px}
.cek.error{border-left-color:var(--err)}
.sehat{background:var(--acs);color:var(--ac);padding:10px 12px;border-radius:8px}
.banner{background:var(--warns);color:var(--warn);padding:9px 12px;border-radius:8px;margin-bottom:10px}
dialog{width:min(560px,94vw);max-height:92vh;border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--ink);padding:16px}
dialog::backdrop{background:rgba(0,0,0,.45)}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.btns{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}
.hari{display:flex;gap:4px;margin:4px 0}.hari button{flex:1;padding:6px 0}.hari button.on{background:var(--ac);color:#fff;border-color:var(--ac)}
pre.kertas{background:#fff;color:#111;border:1px dashed #999;padding:12px;font:13px/1.35 ui-monospace,Menlo,Consolas,monospace;overflow:auto;max-height:65vh;margin:0 auto;width:fit-content;max-width:100%}
textarea.sql{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;min-height:90px}
#toast{position:fixed;left:50%;bottom:18px;transform:translate(-50%,30px);background:var(--ink);color:var(--bg);padding:9px 16px;border-radius:99px;opacity:0;pointer-events:none;transition:.2s;max-width:92vw;z-index:20}
#toast.show{opacity:1;transform:translate(-50%,0)}#toast.err{background:var(--err);color:#fff}
@media(prefers-reduced-motion:reduce){#toast{transition:none}}
button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:2px solid var(--ac);outline-offset:1px}
</style></head><body>
<header><div><h1>Jadwal2</h1><div class="mut" id="dbinfo"></div></div>
<div class="bar" style="margin:0"><button onclick="sinkron()">Sinkron</button><button onclick="location='/api/backup'">Unduh cadangan</button></div></header>
<nav>
<button class="tab on" data-t="ringkas" onclick="show('ringkas')">Ringkasan</button>
<button class="tab" data-t="jadwal" onclick="show('jadwal')">Jadwal</button>
<button class="tab" data-t="proyek" onclick="show('proyek')">Proyek</button>
<button class="tab" data-t="kejadian" onclick="show('kejadian')">Kejadian</button>
<button class="tab" data-t="log" onclick="show('log')">Log</button>
<button class="tab" data-t="sql" onclick="show('sql')">SQL</button>
</nav>
<main>
<section id="p-ringkas">
 <div id="banner"></div><div class="tiles" id="tiles"></div>
 <h2>Pemeriksaan database</h2><div id="cek"></div>
 <h2>Perlu dikerjakan sekarang</h2>
 <div class="wrap"><table><thead><tr><th>ID</th><th>Waktu</th><th>Jadwal</th><th>Status</th><th></th></tr></thead><tbody id="ant"></tbody></table></div>
</section>
<section id="p-jadwal" hidden>
 <div class="bar"><input id="jq" placeholder="Cari judul atau isi" oninput="renderJ()">
 <select id="jp" onchange="renderJ()"></select>
 <select id="jf" onchange="renderJ()"><option value="semua">Semua</option><option value="aktif">Aktif</option><option value="berhenti">Berhenti</option><option value="masalah">Bermasalah</option></select>
 <button class="p" onclick="bukaJ(0)">Tambah jadwal</button></div>
 <div class="wrap"><table><thead><tr><th>#</th><th>Judul</th><th>Jam</th><th>Ulang</th><th>Periode</th><th>Status</th><th>Riwayat</th><th>Berikut</th></tr></thead><tbody id="jt"></tbody></table></div>
</section>
<section id="p-proyek" hidden>
 <div class="bar"><input id="pa_ids" placeholder="No jadwal, mis. 3,5,7-9"><select id="pa_sel" onchange="$('#pa_nama').hidden=this.value!=='+'"></select><input id="pa_nama" placeholder="Nama proyek baru" hidden><button class="p" onclick="aturP()">Pasang proyek</button></div>
 <div class="tiles" id="pt"></div>
 <p class="mut">Klik kartu untuk melihat jadwal proyek itu. Kartu merah = jadwal tanpa proyek.</p>
</section>
<section id="p-kejadian" hidden>
 <div class="bar"><input id="kq" placeholder="Cari judul atau isi" oninput="tunda_()">
 <select id="kstat" onchange="kejadian()"><option value="">Semua status</option><option>menunggu</option><option>selesai</option><option>batal</option><option>terlewat</option></select>
 <select id="kp" onchange="kejadian()"></select>
 <input id="kjid" type="number" min="1" placeholder="No jadwal" oninput="tunda_()"><input id="kdari" type="date" title="Dari" onchange="kejadian()"><input id="ksampai" type="date" title="Sampai" onchange="kejadian()"></div>
 <div class="wrap"><table><thead><tr><th>ID</th><th>Waktu</th><th>Jadwal</th><th>Status</th><th></th></tr></thead><tbody id="kt"></tbody></table></div>
 <p class="mut" id="kn"></p>
</section>
<section id="p-log" hidden>
 <div class="bar"><input id="lq" placeholder="Cari aksi atau detail (mis. tunda, koreksi)" oninput="tunda_()"><input id="ljid" type="number" min="1" placeholder="No jadwal" oninput="tunda_()"></div>
 <div class="wrap"><table><thead><tr><th>Waktu</th><th>Jadwal</th><th>ID</th><th>Aksi</th><th>Detail</th></tr></thead><tbody id="lt"></tbody></table></div>
</section>
<section id="p-sql" hidden>
 <p class="mut">Tabel: jadwal, kejadian, log. Perintah SELECT aman; selain itu perlu izin dan otomatis membuat cadangan.</p>
 <div class="bar"><button onclick="pre('SELECT * FROM jadwal')">jadwal</button><button onclick="pre('SELECT * FROM kejadian ORDER BY id DESC LIMIT 100')">kejadian</button><button onclick="pre('SELECT * FROM log ORDER BY id DESC LIMIT 100')">log</button><button onclick="pre('SELECT sql FROM sqlite_master')">skema</button></div>
 <textarea class="sql" id="sq" spellcheck="false" placeholder="SELECT * FROM kejadian WHERE status='menunggu'"></textarea>
 <div class="bar" style="margin-top:8px"><button class="p" onclick="jalankanSql()">Jalankan</button><label style="margin:0;display:flex;align-items:center;gap:6px"><input type="checkbox" id="stulis" style="width:auto"> izinkan ubah data</label></div>
 <div class="wrap" id="sh" hidden></div>
</section>
</main>

<dialog id="dj"><h3 id="jh"></h3><input type="hidden" id="jid">
 <label>Proyek (wajib)<select id="jpsel" onchange="pilihP()"></select></label><label id="jpbaru" hidden>Nama proyek baru<input id="jproyek" autocomplete="off"></label><datalist id="dlp"></datalist>
 <label>Judul<input id="jjudul"></label>
 <label>Isi / catatan (satu baris satu hal, nominal dijumlah otomatis)<textarea id="jcat" rows="4"></textarea></label>
 <div class="g2"><label>Jam (HH:MM)<input id="jjam" inputmode="numeric"></label><label>Mulai<input type="date" id="jmulai"></label></div>
 <div class="g2"><label>Pengulangan<select id="jtipe" onchange="tipeBaru()"><option value="sekali">Sekali</option><option value="harian">Harian</option><option value="mingguan">Mingguan</option><option value="bulanan">Bulanan</option><option value="nbulan">Tiap N bulan</option><option value="tahunan">Tahunan</option><option value="interval">Tiap N hari</option></select></label>
 <label>Berakhir (kosong = tanpa akhir)<input type="date" id="jakhir"></label></div>
 <label id="jpw"><span id="jph"></span><input id="jparam" oninput="hariDariParam()"></label>
 <div class="hari" id="jhari"></div>
 <div class="btns"><button class="p" onclick="simpanJ()">Simpan</button><button id="jstop" onclick="aksiJ()"></button><button id="jhapus" class="d" onclick="hapusJ()">Hapus</button><button onclick="$('#dj').close()">Tutup</button></div>
</dialog>

<dialog id="dk"><h3>Kejadian</h3><input type="hidden" id="kid"><div id="kinfo"></div>
 <div class="g2"><label>Status<select id="kst"><option>menunggu</option><option>selesai</option><option>batal</option><option>terlewat</option></select></label><label>Tanggal<input type="date" id="ktgl"></label></div>
 <div class="g2"><label>Jam (HH:MM)<input id="kjam"></label><label style="display:flex;align-items:end;gap:6px"><input type="checkbox" id="kreset" style="width:auto;margin:0 0 9px"><span style="padding-bottom:6px">Izinkan cetak lagi hari ini</span></label></div>
 <div class="btns"><button class="p" onclick="koreksi()">Simpan koreksi</button><button onclick="kejId('selesai')">Selesai</button><button onclick="tundaId()">Tunda</button><button onclick="mundurId()">Mundur</button><button onclick="kejId('batal')">Batal</button><button onclick="stopSeri()">Stop seri</button><button onclick="kertas()">Lihat kertas</button><button class="d" onclick="hapusK()">Hapus</button><button onclick="$('#dk').close()">Tutup</button></div>
 <p class="mut">Koreksi mengubah data langsung. Tombol lain memakai aturan yang sama dengan kode di kertas.</p>
</dialog>
<dialog id="dp"><h3>Pratinjau kertas</h3><pre class="kertas" id="kertas"></pre><div class="btns"><button onclick="$('#dp').close()">Tutup</button></div></dialog>
<div id="toast"></div>

<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const tg=s=>s?s.slice(8,10)+'/'+s.slice(5,7):'', tg2=s=>s?tg(s)+'/'+s.slice(2,4):'';
const HARI=['Sen','Sel','Rab','Kam','Jum','Sab','Min'];
let tt,tab='ringkas',JD=[],KJ={},deb;
function toast(m,err){const t=$('#toast');t.textContent=m;t.className='show'+(err?' err':'');clearTimeout(tt);tt=setTimeout(()=>t.className='',4500)}
async function api(p,b){
 const o=b===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)};
 let j;try{j=await (await fetch(p,o)).json()}catch(e){j={ok:false,pesan:'Server tidak menjawab'}}
 if(!j.ok){toast(j.pesan||'Gagal',1);throw j}return j}
const tunda_=()=>{clearTimeout(deb);deb=setTimeout(load,300)};
function show(n){tab=n;document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('on',b.dataset.t===n));
 document.querySelectorAll('main>section').forEach(s=>s.hidden=s.id!=='p-'+n);load()}
function load(){({ringkas,jadwal,proyek,kejadian,log,sql(){}})[tab]()}
async function sinkron(){const r=await api('/api/sinkron',{});toast(r.pesan);load()}
async function perbaiki(k){if(!confirm('Perbaiki sekarang? Cadangan dibuat otomatis.'))return;const r=await api('/api/perbaiki',{kode:k});toast(r.pesan);load()}

/* ---------- ringkasan ---------- */
async function ringkas(){
 const r=await api('/api/ringkas'),s=r.st;
 $('#dbinfo').textContent=`${r.hari}. ${r.db.path}, ${r.db.kb} KB, diubah ${r.db.ubah}`;
 $('#tiles').innerHTML=[
  ['Perlu dikerjakan',s.hari_ini+s.terlewat,`${s.hari_ini} hari ini, ${s.terlewat} terlewat`,s.terlewat],
  ['Tercetak hari ini',s.tercetak,'tidak dicetak dua kali',0],
  ['Jadwal aktif',s.aktif,`${s.berhenti} berhenti`,0],
  ['Kejadian',s.kejadian,`${s.selesai} selesai`,0],
  ['Masalah data',r.cek.length,r.cek.length?'lihat pemeriksaan':'database sehat',r.cek.some(c=>c.tingkat==='error')]
 ].map(t=>`<div class="tile ${t[3]?'bad':''}"><span class="mut">${t[0]}</span><b>${t[1]}</b><span class="mut">${t[2]}</span></div>`).join('');
 $('#cek').innerHTML=r.cek.length?r.cek.map(c=>`<div class="cek ${c.tingkat}"><div><b>${esc(c.judul)}</b> <span class="badge ${c.tingkat==='error'?'err':'warn'}">${c.jumlah}</span><div class="mut">ID ${c.contoh.join(', ')}${c.jumlah>c.contoh.length?', dst.':''}</div><div class="mut">${esc(c.saran||'')}</div></div>${c.perbaiki?`<button onclick="perbaiki('${c.perbaiki}')">${esc(c.label)}</button>`:''}</div>`).join(''):'<div class="sehat">Tidak ada masalah ditemukan.</div>';
 $('#ant').innerHTML=r.ant.map(barisK).join('')||'<tr><td colspan=5 class="mut">Tidak ada jadwal hari ini atau terlewat.</td></tr>';
}
function barisK(k){
 KJ[k.id]=k;const b=[k.proyek?`<span class="badge">@${esc(k.proyek)}</span>`:'<span class="badge warn">tanpa proyek</span>'];
 if(k.telat)b.push(`<span class="badge err">terlewat ${k.telat} hari</span>`);
 if(k.tercetak)b.push('<span class="badge">tercetak hari ini</span>');
 if(k.tgl!==k.tgl_asal)b.push(`<span class="badge warn">asal ${tg(k.tgl_asal)}</span>`);
 if(k.dicetak)b.push(`<span class="badge">cetak ${k.dicetak}x</span>`);
 const mn=k.status==='menunggu';
 return `<tr><td class="id">${k.id}</td><td>${tg(k.tgl)} ${esc(k.jam)}</td><td><b>${esc(k.judul??'(jadwal induk hilang)')}</b> ${b.join(' ')}${k.catatan?`<div class="mut cat">${esc(k.catatan)}</div>`:''}${k.total?`<div class="mut">Total Rp ${k.total.toLocaleString('id-ID')}</div>`:''}</td><td><span class="badge s-${esc(k.status)}">${esc(k.status)}</span></td><td class="aks">${mn?`<button class="p" onclick="kej(${k.id},'selesai')">Selesai</button><button onclick="tundaK(${k.id})">Tunda</button>`:''}<button onclick="bukaK(${k.id})">Buka</button></td></tr>`}

/* ---------- jadwal ---------- */
async function jadwal(){const r=await api('/api/jadwal');JD=r.data;PR=r.proyek;isiPilihanP();renderJ()}
let PR=[],PF='';
function isiPilihanP(){
 const nm=PR.filter(p=>p.nama).map(p=>p.nama);
 $('#dlp').innerHTML=nm.map(n=>`<option value="${esc(n)}">`).join('');
 const opt=v=>`<option value="">Semua proyek</option>${nm.map(n=>`<option ${n===v?'selected':''}>${esc(n)}</option>`).join('')}<option value="__" ${v==='__'?'selected':''}>(tanpa proyek)</option>`;
 /* fix-dropdown-proyek */
 const ops=`<option value="">-- pilih proyek --</option>${nm.map(n=>`<option>${esc(n)}</option>`).join('')}<option value="+">+ Proyek baru...</option>`;
 $('#jpsel').innerHTML=ops;$('#pa_sel').innerHTML=ops;$('#pa_nama').hidden=true;
 $('#jp').innerHTML=opt(PF);$('#kp').innerHTML=opt($('#kp').value||'')}
async function muatP(){PR=(await api('/api/proyek')).data;isiPilihanP()}
async function proyek(){
 await muatP();
 $('#pt').innerHTML=PR.map((p,i)=>`<div class="tile ${p.nama?'':'bad'}" style="cursor:pointer" onclick="lihatP(${i})">
  <span class="mut">${p.nama?'Proyek '+p.no:'Belum punya induk'}</span><b style="font-size:19px">${esc(p.nama||'Tanpa proyek')}</b>
  <div class="mut">${p.jadwal} jadwal, ${p.aktif} aktif</div>
  <div class="mut">${p.kerja} perlu dikerjakan, ${p.menunggu} menunggu</div>
  <div class="mut">${p.selesai} selesai (${p.bulan} bulan ini), tingkat ${esc(p.tingkat)}</div>
  ${p.nama?`<button style="margin-top:6px" onclick="event.stopPropagation();gantiP(${i})">Ganti nama</button>`:''}</div>`).join('')||'<p class="mut">Belum ada jadwal.</p>'}
function pilihP(){const v=$('#jpsel').value;$('#jpbaru').hidden=v!=='+';$('#jproyek').value=v==='+'?'':v;if(v==='+')$('#jproyek').focus()}
function setP(n){const p=PR.find(x=>x.nama&&n&&x.nama.toLowerCase()===n.toLowerCase());$('#jpsel').value=!n?'':p?p.nama:'+';$('#jpbaru').hidden=!(n&&!p);$('#jproyek').value=p?p.nama:(n||'')}
function lihatP(i){PF=PR[i].nama||'__';show('jadwal')}
async function gantiP(i){const p=PR[i],b=prompt(`Nama baru untuk proyek "${p.nama}" (nama yang sudah ada = digabung):`,p.nama);
 if(!b||b===p.nama)return;const r=await api('/api/proyek/ganti',{lama:p.nama,baru:b});toast(r.pesan);load()}
async function aturP(){const r=await api('/api/proyek/atur',{ids:$('#pa_ids').value,proyek:$('#pa_sel').value==='+'?$('#pa_nama').value:$('#pa_sel').value});toast(r.pesan);$('#pa_ids').value='';load()}
function renderJ(){
 PF=$('#jp').value;
 const q=$('#jq').value.toLowerCase(),f=$('#jf').value;
 const rows=JD.filter(j=>(f==='semua'||(f==='aktif'&&j.aktif)||(f==='berhenti'&&!j.aktif)||(f==='masalah'&&j.masalah.length))
  &&(!PF||(PF==='__'?!j.proyek:(j.proyek||'').toLowerCase()===PF.toLowerCase()))
  &&(j.judul+' '+(j.catatan||'')+' '+(j.proyek||'')).toLowerCase().includes(q));
 const grup={};rows.forEach(j=>{const n=j.proyek||'';(grup[n.toLowerCase()]=grup[n.toLowerCase()]||{n,r:[]}).r.push(j)});
 const urut=Object.values(grup).sort((a,b)=>(!a.n)-(!b.n)||a.n.localeCompare(b.n));
 $('#jt').innerHTML=urut.map(g=>`<tr class="grp"><td colspan=8>${g.n?'Proyek: '+esc(g.n):'<span style="color:var(--err)">Tanpa proyek</span> <span class="mut">buka jadwal lalu isi proyeknya</span>'} <span class="badge">${g.r.length}</span></td></tr>`+g.r.map(barisJ).join('')).join('')||'<tr><td colspan=8 class="mut">Belum ada jadwal yang cocok.</td></tr>';
}
function barisJ(j){return `<tr onclick="bukaJ(${j.id})"><td class="id">${j.id}</td><td><b>${esc(j.judul)}</b>${j.nabung?` <span class="badge">$${esc(j.nabung)}</span>`:''}${j.masalah.length?` <span class="badge err">${esc(j.masalah.join('; '))}</span>`:''}${j.catatan?`<div class="mut cat">${esc(j.catatan)}</div>`:''}${j.total?`<div class="mut">Total Rp ${j.total.toLocaleString('id-ID')}</div>`:''}</td><td>${esc(j.jam)}</td><td>${esc(j.ulang)}</td><td>${tg2(j.mulai)}${j.akhir?' s/d '+tg2(j.akhir):''}</td><td><span class="badge ${j.aktif?'s-selesai':'s-batal'}">${j.aktif?'aktif':'berhenti'}</span></td><td class="mut">${j.st.selesai} selesai, ${j.st.terlewat} terlewat, ${j.st.batal} batal, ${j.st.menunggu} menunggu</td><td>${j.berikut?tg2(j.berikut):'-'}</td></tr>`}
const HINT={sekali:'',harian:'',mingguan:'Hari: 0=Sen sampai 6=Min, pisahkan koma',bulanan:'Tanggal tiap bulan (1-31)',nbulan:'Tiap N bulan, tanggal (contoh 2,15 = tiap 2 bulan tgl 15)',interval:'Tiap berapa hari',tahunan:'Tiap berapa tahun (kosong = 1)'};
$('#jhari').innerHTML=HARI.map((h,i)=>`<button type="button" data-h="${i}" onclick="toggleHari(${i})">${h}</button>`).join('');
function hariDariParam(){const s=$('#jparam').value.split(',').map(x=>x.trim());document.querySelectorAll('#jhari button').forEach(b=>b.classList.toggle('on',s.includes(b.dataset.h)))}
function toggleHari(i){const s=new Set($('#jparam').value.split(',').map(x=>x.trim()).filter(x=>x!==''));s.has(String(i))?s.delete(String(i)):s.add(String(i));$('#jparam').value=[...s].sort().join(',');hariDariParam()}
function tipeUI(){const t=$('#jtipe').value;$('#jpw').hidden=!HINT[t];$('#jph').textContent=HINT[t];$('#jhari').hidden=t!=='mingguan';hariDariParam()}
function tipeBaru(){const t=$('#jtipe').value,d=new Date($('#jmulai').value+'T00:00'),tgl=isNaN(d)?1:d.getDate(),wd=isNaN(d)?0:(d.getDay()+6)%7;
 $('#jparam').value={mingguan:String(wd),bulanan:String(tgl),nbulan:'1,'+tgl,interval:'2',tahunan:''}[t]??'';tipeUI()}
function bukaJ(id){
 const j=id?JD.find(x=>x.id===id):{id:0,judul:'',catatan:'',jam:'08:00',tipe:'sekali',param:'',mulai:new Date().toLocaleDateString('sv'),akhir:'',aktif:1};
 $('#jh').textContent=id?`Jadwal #${id}${j.aktif?'':' (berhenti)'}`:'Jadwal baru';
 $('#jid').value=j.id;setP(j.proyek||(PF&&PF!=='__'?PF:''));$('#jjudul').value=j.judul;$('#jcat').value=j.catatan||'';$('#jjam').value=j.jam;$('#jmulai').value=j.mulai;$('#jakhir').value=j.akhir||'';
 $('#jtipe').value=TIPE_OK(j.tipe)?j.tipe:'sekali';$('#jparam').value=j.param||'';
 $('#jstop').hidden=$('#jhapus').hidden=!id;$('#jstop').textContent=j.aktif?'Hentikan':'Aktifkan lagi';
 tipeUI();$('#dj').showModal()}
const TIPE_OK=t=>t in HINT;
async function simpanJ(){
 if(!$('#jproyek').value.trim()){toast('Proyek wajib diisi',1);$('#jproyek').focus();return}
 const r=await api('/api/jadwal/simpan',{id:+$('#jid').value||null,judul:$('#jjudul').value,proyek:$('#jproyek').value.trim(),catatan:$('#jcat').value,jam:$('#jjam').value,tipe:$('#jtipe').value,param:$('#jparam').value,mulai:$('#jmulai').value,akhir:$('#jakhir').value||null});
 toast(r.pesan);$('#dj').close();load()}
async function aksiJ(){const id=+$('#jid').value,j=JD.find(x=>x.id===id);const r=await api(`/api/jadwal/${id}/${j.aktif?'stop':'aktif'}`,{});toast(r.pesan);$('#dj').close();load()}
async function hapusJ(){const id=+$('#jid').value;if(!confirm(`Hapus jadwal #${id} beserta SEMUA riwayatnya? Cadangan dibuat otomatis.`))return;const r=await api(`/api/jadwal/${id}/hapus`,{});toast(r.pesan);$('#dj').close();load()}

/* ---------- kejadian ---------- */
async function kejadian(){
 if(!PR.length)await muatP();
 const p=new URLSearchParams({status:$('#kstat').value,proyek:$('#kp').value,q:$('#kq').value,jid:$('#kjid').value,dari:$('#kdari').value,sampai:$('#ksampai').value});
 const r=await api('/api/kejadian?'+p);
 $('#kt').innerHTML=r.data.map(barisK).join('')||'<tr><td colspan=5 class="mut">Tidak ada kejadian yang cocok.</td></tr>';
 $('#kn').textContent=`${r.data.length} kejadian ditampilkan (maksimal 200, terbaru dulu).`}
async function kej(id,aksi,body={}){const r=await api(`/api/kejadian/${id}/${aksi}`,body);toast(r.pesan||'Selesai');document.querySelectorAll('dialog[open]').forEach(d=>d.close());load();return r}
const kejId=a=>kej(+$('#kid').value,a);
function tundaK(id){const n=prompt('Tunda berapa hari dari hari ini?','1');if(n)kej(id,'tunda',{n})}
const tundaId=()=>tundaK(+$('#kid').value);
function mundurId(){const n=prompt('Mundur berapa jam dari sekarang, atau ke jam tertentu (07:30)?','1');if(n)kej(+$('#kid').value,'mundur',{n})}
function stopSeri(){if(confirm('Hentikan seluruh seri jadwal ini?'))kejId('stopseri')}
function hapusK(){if(confirm('Hapus kejadian ini? Cadangan dibuat otomatis.'))kejId('hapus')}
const koreksi=()=>kej(+$('#kid').value,'koreksi',{status:$('#kst').value,tgl:$('#ktgl').value,jam:$('#kjam').value,reset_cetak:$('#kreset').checked});
async function kertas(){const r=await api(`/api/kejadian/${$('#kid').value}/kertas`,{});$('#kertas').textContent=r.teks;$('#dp').showModal()}
function bukaK(id){
 const k=KJ[id];$('#kid').value=id;
 $('#kinfo').innerHTML=`<b class="id">#${id}</b> <b>${esc(k.judul??'(jadwal induk hilang)')}</b><div class="mut">jadwal #${k.jadwal_id}, asal ${esc(k.tgl_asal)}, dicetak ${k.dicetak||0}x${k.dicetak_tgl?', terakhir '+esc(k.dicetak_tgl):''}</div>`;
 $('#kst').value=k.status;$('#ktgl').value=k.tgl;$('#kjam').value=k.jam;$('#kreset').checked=false;$('#dk').showModal()}

/* ---------- log ---------- */
async function log(){
 const p=new URLSearchParams({q:$('#lq').value,jid:$('#ljid').value});
 const r=await api('/api/log?'+p);
 $('#lt').innerHTML=r.data.map(l=>`<tr><td class="mut">${esc(l.waktu.slice(5,16))}</td><td>#${l.jadwal_id} ${esc(l.judul??'(dihapus)')}</td><td class="id">${l.kejadian_id??''}</td><td><span class="badge">${esc(l.aksi)}</span></td><td class="mut">${esc(l.detail)}</td></tr>`).join('')||'<tr><td colspan=5 class="mut">Log kosong.</td></tr>'}

/* ---------- SQL ---------- */
const pre=s=>{$('#sq').value=s;jalankanSql()};
async function jalankanSql(){
 const r=await api('/api/sql',{sql:$('#sq').value,tulis:$('#stulis').checked}),h=$('#sh');h.hidden=false;
 if(!r.kolom){h.innerHTML=`<p style="padding:10px">${esc(r.pesan)}</p>`;load();return}
 h.innerHTML=`<table><thead><tr>${r.kolom.map(c=>`<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>${r.baris.map(b=>`<tr>${b.map(v=>`<td>${v===null?'<span class="mut">NULL</span>':esc(v)}</td>`).join('')}</tr>`).join('')}</tbody></table><p class="mut" style="padding:0 10px">${r.baris.length} baris (maks 500)</p>`}

show('ringkas');
</script></body></html>
"""


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Dasbor web untuk database jadwal.py")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5055)
    a = ap.parse_args()
    print(f"Database : {J.DB}")
    print(f"Buka     : http://{'127.0.0.1' if a.host == '0.0.0.0' else a.host}:{a.port}")
    if a.host != "127.0.0.1" and not os.environ.get("JADWAL_PASS"):
        print("PERINGATAN: tanpa JADWAL_PASS, siapa pun di jaringan ini bisa mengubah data.")
    app.run(host=a.host, port=a.port, threaded=False, debug=False)
