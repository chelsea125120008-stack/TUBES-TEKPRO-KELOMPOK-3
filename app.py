"""SiLab Geofisika: peminjaman ruang dan alat laboratorium (Flask + SQLite)."""
import os
import secrets
import sqlite3
from datetime import date, datetime, timedelta
from functools import wraps

import click
from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
DEV = os.environ.get("SILAB_DEV") == "1"  # mode pengembangan: kunci dev + akun demo
_secret = os.environ.get("SECRET_KEY")
if not _secret:
    if not DEV:
        raise RuntimeError("SECRET_KEY belum diatur. Isi environment variable SECRET_KEY "
                           "(atau jalankan dengan SILAB_DEV=1 untuk pengembangan lokal).")
    _secret = "dev-only-key"
app.config["SECRET_KEY"] = _secret
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = not DEV
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "silab.db"))

KONDISI = ["Baik", "Rusak ringan", "Rusak berat"]
STATUS_ALAT = ["tersedia", "rusak", "kalibrasi"]  # ketersediaan jadwal dihitung dari bentrok, bukan status
MAKS_GAGAL_LOGIN = 5
JENDELA_LOGIN_MENIT = 10
MIN_HARI_SEBELUM = 2  # aturan: pengajuan paling lambat H-2

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, nama TEXT NOT NULL, username TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('mahasiswa','dosen','laboran','kepala','admin')),
  aktif INTEGER NOT NULL DEFAULT 1 CHECK(aktif IN (0,1)));
CREATE TABLE IF NOT EXISTS ruang(id INTEGER PRIMARY KEY, nama TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS alat(
  id INTEGER PRIMARY KEY, kode TEXT UNIQUE NOT NULL, nama TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'tersedia');
CREATE TABLE IF NOT EXISTS peminjaman(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  ruang_id INTEGER NOT NULL REFERENCES ruang(id),
  tanggal TEXT NOT NULL, mulai TEXT NOT NULL, selesai TEXT NOT NULL,
  keperluan TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'Menunggu',
  alasan_tolak TEXT, dibuat TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS detail_alat(
  peminjaman_id INTEGER NOT NULL REFERENCES peminjaman(id),
  alat_id INTEGER NOT NULL REFERENCES alat(id),
  PRIMARY KEY(peminjaman_id, alat_id));
CREATE TABLE IF NOT EXISTS pengembalian(
  peminjaman_id INTEGER PRIMARY KEY REFERENCES peminjaman(id),
  lengkap INTEGER NOT NULL, kondisi TEXT NOT NULL, catatan TEXT,
  terlambat INTEGER NOT NULL, tanggal_kembali TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS login_gagal(
  id INTEGER PRIMARY KEY, username TEXT NOT NULL, ip TEXT NOT NULL, waktu TEXT NOT NULL);
"""


# ---------- database ----------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript(SCHEMA)
    # Migrasi v3: pertahankan ID akun dan relasi peminjaman.
    kolom = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
    if "aktif" not in kolom:
        db.commit()
        db.execute("PRAGMA foreign_keys=OFF")
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE users_v4(
                id INTEGER PRIMARY KEY, nama TEXT NOT NULL, username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('mahasiswa','dosen','laboran','kepala','admin')),
                aktif INTEGER NOT NULL DEFAULT 1 CHECK(aktif IN (0,1)))""")
            db.execute("INSERT INTO users_v4(id,nama,username,password_hash,role) SELECT id,nama,username,password_hash,role FROM users")
            db.execute("DROP TABLE users")
            db.execute("ALTER TABLE users_v4 RENAME TO users")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Migrasi database gagal: relasi tidak valid.")
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.execute("PRAGMA foreign_keys=ON")
    if db.execute("SELECT COUNT(*) FROM ruang").fetchone()[0] == 0:
        db.executemany("INSERT INTO ruang(nama) VALUES(?)",
                       [("Lab Geolistrik",), ("Lab Seismik",), ("Lab Komputasi",), ("Lab Petrofisika",)])
        db.executemany("INSERT INTO alat(kode,nama) VALUES(?,?)", [
            ("RES-01", "Resistivitymeter"), ("RES-02", "Resistivitymeter"),
            ("RES-03", "Resistivitymeter"), ("MAG-01", "Magnetometer PPM"),
            ("GEO-01", "Set geophone"), ("GPS-01", "GPS geodetik")])
    # Akun demo (password demo123) HANYA di mode pengembangan.
    if DEV and db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        for nama, uname, role in [
            ("Rina Wulandari", "mahasiswa1", "mahasiswa"),
            ("Bagas Pratama", "mahasiswa2", "mahasiswa"),
            ("Dr. Santoso", "dosen1", "dosen"),
            ("Pak Laboran", "laboran1", "laboran"),
            ("Kepala Lab", "kepala1", "kepala"),
        ]:
            db.execute("INSERT INTO users(nama,username,password_hash,role) VALUES(?,?,?,?)",
                       (nama, uname, generate_password_hash("demo123"), role))
    db.commit()


ROLES = ("mahasiswa", "dosen", "laboran", "kepala", "admin")


@app.cli.command("tambah-user")
@click.argument("username")
@click.argument("nama")
@click.argument("role", type=click.Choice(ROLES))
@click.password_option()
def tambah_user(username, nama, role, password):
    """Buat akun: flask --app app tambah-user USERNAME "Nama Lengkap" ROLE"""
    if len(password) < 8:
        raise click.ClickException("Password minimal 8 karakter.")
    db = get_db()
    try:
        db.execute("INSERT INTO users(nama,username,password_hash,role) VALUES(?,?,?,?)",
                   (nama, username, generate_password_hash(password), role))
    except sqlite3.IntegrityError:
        raise click.ClickException("Username sudah dipakai.")
    db.commit()
    click.echo(f"Akun {username} ({role}) dibuat.")


# ---------- auth ----------
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    return get_db().execute("SELECT * FROM users WHERE id=? AND aktif=1", (uid,)).fetchone()


def login_required(*roles):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            u = current_user()
            if not u:
                return redirect(url_for("login"))
            if roles and u["role"] not in roles:
                abort(403)
            return f(*a, **kw)
        return wrapper
    return deco


@app.before_request
def cek_csrf():
    if request.method == "POST":
        token = session.get("csrf")
        if not token or not secrets.compare_digest(token, request.form.get("csrf", "")):
            abort(400)


@app.context_processor
def inject():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf": session["csrf"], "user": current_user()}


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        db = get_db()
        uname = request.form.get("username", "").strip()[:80]
        ip = request.remote_addr or "?"
        batas = (datetime.now() - timedelta(minutes=JENDELA_LOGIN_MENIT)).isoformat()
        db.execute("DELETE FROM login_gagal WHERE waktu < ?", (batas,))
        gagal = db.execute("SELECT COUNT(*) FROM login_gagal WHERE username=? AND ip=?",
                           (uname, ip)).fetchone()[0]
        if gagal >= MAKS_GAGAL_LOGIN:
            db.commit()
            flash(f"Terlalu banyak percobaan. Coba lagi dalam {JENDELA_LOGIN_MENIT} menit.", "error")
            return render_template("login.html"), 429
        u = db.execute("SELECT * FROM users WHERE username=?", (uname,)).fetchone()
        if u and u["aktif"] and check_password_hash(u["password_hash"], request.form.get("password", "")):
            db.execute("DELETE FROM login_gagal WHERE username=? AND ip=?", (uname, ip))
            db.commit()
            session.clear()
            session["uid"] = u["id"]
            return redirect(url_for("admin_dashboard" if u["role"] == "admin" else "jadwal"))
        db.execute("INSERT INTO login_gagal(username,ip,waktu) VALUES(?,?,?)",
                   (uname, ip, datetime.now().isoformat()))
        db.commit()
        flash("Username atau password salah.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- aturan bentrok ----------
def cek_bentrok(db, ruang_id, tanggal, mulai, selesai, alat_ids, exclude_id=None):
    """Kembalikan daftar pesan bentrok. Dua rentang bentrok jika
    mulai_baru < selesai_lama DAN selesai_baru > mulai_lama."""
    pesan = []
    ex = " AND p.id != ?" if exclude_id else ""
    ex_args = [exclude_id] if exclude_id else []
    base = ("p.tanggal=? AND p.status IN ('Menunggu','Disetujui') "
            "AND p.mulai < ? AND p.selesai > ?" + ex)
    args = [tanggal, selesai, mulai] + ex_args

    for r in db.execute(f"SELECT p.mulai, p.selesai FROM peminjaman p WHERE p.ruang_id=? AND {base}",
                        [ruang_id] + args):
        pesan.append(f"Ruang sudah dipakai pada {r['mulai']}-{r['selesai']}.")

    if alat_ids:
        marks = ",".join("?" * len(alat_ids))
        for r in db.execute(
                f"""SELECT DISTINCT a.kode, a.nama FROM detail_alat d
                    JOIN peminjaman p ON p.id=d.peminjaman_id
                    JOIN alat a ON a.id=d.alat_id
                    WHERE d.alat_id IN ({marks}) AND {base}""", list(alat_ids) + args):
            pesan.append(f"Alat {r['kode']} ({r['nama']}) sudah dipakai pada jam itu.")
    return pesan


def alat_tidak_tersedia(db, alat_ids):
    if not alat_ids:
        return []
    marks = ",".join("?" * len(alat_ids))
    return [r["kode"] for r in db.execute(
        f"SELECT kode FROM alat WHERE id IN ({marks}) AND status != 'tersedia'", list(alat_ids))]


def parse_tanggal(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def parse_jam(s):
    try:
        return datetime.strptime(s, "%H:%M").strftime("%H:%M")
    except (TypeError, ValueError):
        return None


# ---------- halaman ----------
@app.route("/")
@login_required()
def jadwal():
    db = get_db()
    ruang_id = request.args.get("ruang", type=int)
    awal = date.today()
    akhir = awal + timedelta(days=13)
    sql = """SELECT p.*, r.nama AS ruang, u.nama AS peminjam FROM peminjaman p
             JOIN ruang r ON r.id=p.ruang_id JOIN users u ON u.id=p.user_id
             WHERE p.status IN ('Menunggu','Disetujui') AND p.tanggal BETWEEN ? AND ?"""
    args = [awal.isoformat(), akhir.isoformat()]
    if ruang_id:
        sql += " AND p.ruang_id=?"
        args.append(ruang_id)
    sql += " ORDER BY p.tanggal, p.mulai"
    return render_template("jadwal.html", rows=db.execute(sql, args).fetchall(),
                           ruang=db.execute("SELECT * FROM ruang ORDER BY nama").fetchall(),
                           pilih=ruang_id, awal=awal, akhir=akhir)


@app.route("/alat", methods=["GET", "POST"])
@login_required()
def daftar_alat():
    db = get_db()
    if request.method == "POST":
        if current_user()["role"] not in ("laboran", "kepala", "admin"):
            abort(403)
        status = request.form.get("status")
        if status in STATUS_ALAT:
            db.execute("UPDATE alat SET status=? WHERE id=?", (status, request.form.get("id", type=int)))
            db.commit()
            flash("Status alat diperbarui.", "ok")
        return redirect(url_for("daftar_alat"))
    return render_template("alat.html", alat=db.execute("SELECT * FROM alat ORDER BY kode").fetchall(),
                           statuses=STATUS_ALAT)


@app.route("/ajukan", methods=["GET", "POST"])
@login_required("mahasiswa", "dosen")
def ajukan():
    db = get_db()
    u = current_user()
    ruang = db.execute("SELECT * FROM ruang ORDER BY nama").fetchall()
    alat = db.execute("SELECT * FROM alat WHERE status='tersedia' ORDER BY kode").fetchall()
    form, errors = request.form, []
    if request.method == "POST":
        tgl = parse_tanggal(form.get("tanggal"))
        mulai, selesai = parse_jam(form.get("mulai")), parse_jam(form.get("selesai"))
        ruang_id = form.get("ruang", type=int)
        keperluan = form.get("keperluan", "").strip()
        valid_alat = {a["id"] for a in alat}
        diminta = {int(x) for x in form.getlist("alat") if x.isdigit()}
        alat_ids = diminta & valid_alat
        if diminta - valid_alat:
            errors.append("Ada alat yang dipilih tapi sedang tidak tersedia (rusak/kalibrasi). "
                          "Muat ulang halaman dan pilih alat lain.")

        if not db.execute("SELECT 1 FROM ruang WHERE id=?", (ruang_id,)).fetchone():
            errors.append("Pilih ruang.")
        if not tgl:
            errors.append("Tanggal tidak valid.")
        elif tgl < date.today() + timedelta(days=MIN_HARI_SEBELUM):
            errors.append(f"Pengajuan paling lambat {MIN_HARI_SEBELUM} hari sebelum pemakaian.")
        if not mulai or not selesai or mulai >= selesai:
            errors.append("Jam selesai harus setelah jam mulai.")
        if not keperluan:
            errors.append("Keperluan wajib diisi.")
        if db.execute("SELECT 1 FROM peminjaman WHERE user_id=? AND status='Disetujui' AND tanggal<?",
                      (u["id"], date.today().isoformat())).fetchone():
            errors.append("Masih ada alat yang belum dikembalikan.")
        if not errors:
            errors += cek_bentrok(db, ruang_id, tgl.isoformat(), mulai, selesai, alat_ids)
        if not errors:
            cur = db.execute(
                "INSERT INTO peminjaman(user_id,ruang_id,tanggal,mulai,selesai,keperluan,dibuat) VALUES(?,?,?,?,?,?,?)",
                (u["id"], ruang_id, tgl.isoformat(), mulai, selesai, keperluan, datetime.now().isoformat()))
            db.executemany("INSERT INTO detail_alat VALUES(?,?)", [(cur.lastrowid, i) for i in alat_ids])
            db.commit()
            flash("Pengajuan terkirim, menunggu persetujuan laboran.", "ok")
            return redirect(url_for("riwayat"))
    return render_template("ajukan.html", ruang=ruang, alat=alat, form=form, errors=errors,
                           min_tanggal=(date.today() + timedelta(days=MIN_HARI_SEBELUM)).isoformat())


@app.route("/riwayat")
@login_required("mahasiswa", "dosen")
def riwayat():
    rows = get_db().execute(
        """SELECT p.*, r.nama AS ruang,
           (SELECT group_concat(a.kode, ', ') FROM detail_alat d JOIN alat a ON a.id=d.alat_id
            WHERE d.peminjaman_id=p.id) AS alat
           FROM peminjaman p JOIN ruang r ON r.id=p.ruang_id
           WHERE p.user_id=? ORDER BY p.tanggal DESC, p.mulai""", (current_user()["id"],)).fetchall()
    return render_template("riwayat.html", rows=rows)


SQL_DETAIL = """SELECT p.*, r.nama AS ruang, u.nama AS peminjam,
    (SELECT group_concat(a.kode, ', ') FROM detail_alat d JOIN alat a ON a.id=d.alat_id
     WHERE d.peminjaman_id=p.id) AS alat
    FROM peminjaman p JOIN ruang r ON r.id=p.ruang_id JOIN users u ON u.id=p.user_id"""


@app.route("/persetujuan")
@login_required("laboran", "kepala", "admin")
def persetujuan():
    db = get_db()
    rows = []
    for p in db.execute(SQL_DETAIL + " WHERE p.status='Menunggu' ORDER BY p.tanggal, p.mulai").fetchall():
        ids = [r["alat_id"] for r in db.execute("SELECT alat_id FROM detail_alat WHERE peminjaman_id=?", (p["id"],))]
        rows.append({"p": p, "bentrok": cek_bentrok(db, p["ruang_id"], p["tanggal"], p["mulai"], p["selesai"], ids, p["id"])})
    return render_template("persetujuan.html", rows=rows)


@app.post("/persetujuan/<int:pid>")
@login_required("laboran", "kepala", "admin")
def keputusan(pid):
    db = get_db()
    p = db.execute("SELECT * FROM peminjaman WHERE id=? AND status='Menunggu'", (pid,)).fetchone()
    if not p:
        abort(404)
    aksi = request.form.get("aksi")
    if aksi == "setuju":
        ids = [r["alat_id"] for r in db.execute("SELECT alat_id FROM detail_alat WHERE peminjaman_id=?", (pid,))]
        masalah = cek_bentrok(db, p["ruang_id"], p["tanggal"], p["mulai"], p["selesai"], ids, pid)
        if p["tanggal"] < date.today().isoformat():
            masalah.append("Tanggal pemakaian sudah lewat; tolak pengajuan ini.")
        rusak = alat_tidak_tersedia(db, ids)
        if rusak:
            masalah.append("Alat tidak tersedia: " + ", ".join(rusak) + ".")
        if masalah:  # bentrok diperiksa ulang saat persetujuan
            flash(" ".join(masalah), "error")
        else:
            db.execute("UPDATE peminjaman SET status='Disetujui' WHERE id=?", (pid,))
            db.commit()
            flash("Peminjaman disetujui.", "ok")
    elif aksi == "tolak":
        alasan = request.form.get("alasan", "").strip()
        if not alasan:
            flash("Alasan penolakan wajib diisi.", "error")
        else:
            db.execute("UPDATE peminjaman SET status='Ditolak', alasan_tolak=? WHERE id=?", (alasan, pid))
            db.commit()
            flash("Peminjaman ditolak.", "ok")
    else:
        abort(400)
    return redirect(url_for("persetujuan"))


@app.route("/pengembalian")
@login_required("laboran", "kepala", "admin")
def pengembalian():
    rows = get_db().execute(SQL_DETAIL + " WHERE p.status='Disetujui' ORDER BY p.tanggal, p.mulai").fetchall()
    return render_template("pengembalian.html", rows=rows, kondisi=KONDISI, hari_ini=date.today().isoformat())


@app.post("/pengembalian/<int:pid>")
@login_required("laboran", "kepala", "admin")
def simpan_pengembalian(pid):
    db = get_db()
    p = db.execute("SELECT * FROM peminjaman WHERE id=? AND status='Disetujui'", (pid,)).fetchone()
    if not p:
        abort(404)
    kondisi = request.form.get("kondisi")
    if kondisi not in KONDISI:
        abort(400)
    lengkap = 1 if request.form.get("lengkap") else 0
    terlambat = 1 if date.today().isoformat() > p["tanggal"] else 0
    db.execute("INSERT INTO pengembalian VALUES(?,?,?,?,?,?)",
               (pid, lengkap, kondisi, request.form.get("catatan", "").strip(), terlambat, date.today().isoformat()))
    bermasalah = (not lengkap) or kondisi != "Baik"
    db.execute("UPDATE peminjaman SET status=? WHERE id=?", ("Bermasalah" if bermasalah else "Dikembalikan", pid))
    if bermasalah:  # alat rusak/kurang tidak bisa dipilih lagi sampai laboran mengubah statusnya
        db.execute("UPDATE alat SET status='rusak' WHERE id IN (SELECT alat_id FROM detail_alat WHERE peminjaman_id=?)", (pid,))
    db.commit()
    flash("Pengembalian dicatat" + (" (perlu tindak lanjut)." if bermasalah else "."), "ok")
    return redirect(url_for("pengembalian"))


# ---------- administrasi sistem ----------
@app.get("/admin")
@login_required("admin")
def admin_dashboard():
    db = get_db()
    stats = {"Akun aktif": db.execute("SELECT COUNT(*) FROM users WHERE aktif=1").fetchone()[0],
             "Ruangan": db.execute("SELECT COUNT(*) FROM ruang").fetchone()[0],
             "Alat": db.execute("SELECT COUNT(*) FROM alat").fetchone()[0],
             "Pengajuan menunggu": db.execute("SELECT COUNT(*) FROM peminjaman WHERE status='Menunggu'").fetchone()[0],
             "Alat tidak tersedia": db.execute("SELECT COUNT(*) FROM alat WHERE status!='tersedia'").fetchone()[0],
             "Total peminjaman": db.execute("SELECT COUNT(*) FROM peminjaman").fetchone()[0]}
    status = db.execute("SELECT status, COUNT(*) AS jumlah FROM peminjaman GROUP BY status ORDER BY status").fetchall()
    return render_template("admin_dashboard.html", stats=stats, status=status)


@app.route("/admin/users", methods=["GET", "POST"])
@login_required("admin")
def admin_users():
    db = get_db()
    if request.method == "POST":
        nama = request.form.get("nama", "").strip()
        username = request.form.get("username", "").strip()
        role = request.form.get("role", "")
        password = request.form.get("password", "")
        if not nama or not username or len(username)>80 or role not in ROLES[:-1] or len(password)<8:
            flash("Lengkapi data, pilih peran non-admin, dan gunakan password minimal 8 karakter.", "error")
        else:
            try:
                db.execute("INSERT INTO users(nama,username,password_hash,role) VALUES(?,?,?,?)",
                           (nama,username,generate_password_hash(password),role))
                db.commit()
                flash("Akun pengguna ditambahkan.", "ok")
            except sqlite3.IntegrityError:
                db.rollback()
                flash("Username sudah digunakan.", "error")
        return redirect(url_for("admin_users"))
    rows = db.execute("SELECT id,nama,username,role,aktif FROM users ORDER BY nama").fetchall()
    return render_template("admin_users.html", rows=rows, roles=ROLES[:-1])


@app.post("/admin/users/<int:uid>")
@login_required("admin")
def admin_edit_user(uid):
    db = get_db()
    target = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not target:
        abort(404)
    # Akun admin lain hanya dikelola di server; akun sendiri boleh ubah nama/password.
    sendiri = uid == current_user()["id"]
    if target["role"] == "admin" and not sendiri:
        abort(403)
    nama = request.form.get("nama", "").strip()
    role = target["role"] if sendiri else request.form.get("role", "")
    aktif = 1 if sendiri or request.form.get("aktif") == "1" else 0
    password = request.form.get("password", "")
    if not nama or (not sendiri and role not in ROLES[:-1]) or (password and len(password)<8):
        flash("Data tidak valid. Password baru minimal 8 karakter.", "error")
    else:
        db.execute("UPDATE users SET nama=?,role=?,aktif=? WHERE id=?", (nama,role,aktif,uid))
        if password:
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password),uid))
            db.execute("DELETE FROM login_gagal WHERE username=?", (target["username"],))
        db.commit()
        flash("Akun diperbarui.", "ok")
        if sendiri and password:
            session.clear()
            return redirect(url_for("login"))
    return redirect(url_for("admin_users"))


@app.route("/admin/inventaris", methods=["GET", "POST"])
@login_required("admin")
def admin_inventaris():
    db = get_db()
    if request.method == "POST":
        jenis = request.form.get("jenis")
        aksi = request.form.get("aksi")
        ident = request.form.get("id", type=int)
        nama = request.form.get("nama", "").strip()
        kode = request.form.get("kode", "").strip().upper()
        status = request.form.get("status")
        if jenis not in ("alat", "ruang") or aksi not in ("tambah", "edit", "hapus"):
            abort(400)
        if aksi != "tambah" and not db.execute(f"SELECT 1 FROM {jenis} WHERE id=?", (ident,)).fetchone():
            abort(404)
        try:
            if aksi == "hapus":
                # Foreign keys menjaga riwayat. Jangan hapus ruang/alat terakhir.
                if db.execute(f"SELECT COUNT(*) FROM {jenis}").fetchone()[0] <= 1:
                    raise ValueError("Minimal satu data harus dipertahankan.")
                db.execute(f"DELETE FROM {jenis} WHERE id=?", (ident,))
            else:
                if not nama or (jenis == "alat" and (not kode or status not in STATUS_ALAT)):
                    raise ValueError("Lengkapi nama, kode dan status yang diperlukan.")
                if jenis == "alat":
                    if aksi == "tambah":
                        db.execute("INSERT INTO alat(kode,nama,status) VALUES(?,?,?)", (kode,nama,status))
                    else:
                        db.execute("UPDATE alat SET kode=?,nama=?,status=? WHERE id=?", (kode,nama,status,ident))
                elif aksi == "tambah":
                    db.execute("INSERT INTO ruang(nama) VALUES(?)", (nama,))
                else:
                    db.execute("UPDATE ruang SET nama=? WHERE id=?", (nama,ident))
            db.commit()
            flash("Data inventaris berhasil diperbarui.", "ok")
        except ValueError as e:
            db.rollback()
            flash(str(e), "error")
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Data duplikat atau sudah digunakan dalam riwayat peminjaman; data tidak dapat dihapus.", "error")
        return redirect(url_for("admin_inventaris"))
    return render_template("admin_inventaris.html", alat=db.execute("SELECT * FROM alat ORDER BY kode").fetchall(),
                           ruang=db.execute("SELECT * FROM ruang ORDER BY nama").fetchall(), statuses=STATUS_ALAT)


@app.get("/admin/riwayat")
@login_required("admin")
def admin_riwayat():
    rows = get_db().execute(SQL_DETAIL + " ORDER BY p.tanggal DESC, p.mulai DESC").fetchall()
    kembali = {r["peminjaman_id"]: r for r in get_db().execute("SELECT * FROM pengembalian")}
    return render_template("admin_riwayat.html", rows=rows, kembali=kembali)


with app.app_context():
    init_db()

def _buka_tunnel(port):
    """Opsional: buat link publik https lewat cloudflared dan cetak ke terminal."""
    import atexit, re, shutil, subprocess, threading
    exe = shutil.which("cloudflared")
    if not exe:
        print("cloudflared belum terpasang (winget install Cloudflare.cloudflared). Link publik dilewati.")
        return
    proc = subprocess.Popen([exe, "tunnel", "--url", f"http://127.0.0.1:{port}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    atexit.register(proc.terminate)

    def baca():
        tampil = False
        for baris in proc.stderr:  # terus dikuras agar proses tidak tersumbat
            m = re.search(r"https://[\w-]+\.trycloudflare\.com", baris)
            if m and not tampil:
                tampil = True
                print(f"\n>>> LINK PUBLIK: {m.group(0)}\n", flush=True)
    threading.Thread(target=baca, daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    publik = os.environ.get("SILAB_PUBLIC") == "1"
    if publik and DEV:
        raise SystemExit("SILAB_PUBLIC=1 tidak boleh bersama SILAB_DEV=1 (akun demo dan debugger akan terbuka ke internet). "
                         "Atur SECRET_KEY, buat akun dengan 'flask --app app tambah-user', lalu jalankan tanpa SILAB_DEV.")
    debug = DEV and not publik
    # Dengan debug, proses utama dijalankan dua kali; buka browser/tunnel hanya sekali.
    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        import threading, webbrowser
        if os.environ.get("SILAB_BUKA_BROWSER", "1") == "1":
            threading.Timer(1.2, webbrowser.open, args=[f"http://127.0.0.1:{port}"]).start()
        if publik:
            _buka_tunnel(port)
    app.run(port=port, debug=debug)
