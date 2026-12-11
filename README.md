# SiLab Geofisika

Peminjaman ruang dan alat Laboratorium Geofisika. Flask + SQLite.

## Pengembangan lokal
```
pip install -r requirements.txt
SILAB_DEV=1 python app.py
```
Buka http://127.0.0.1:5000. Mode `SILAB_DEV=1` membuat akun demo (password `demo123`):
mahasiswa1, mahasiswa2, dosen1, laboran1, kepala1. Akun demo TIDAK dibuat di luar mode ini.

## Browser otomatis dan link publik
- `python app.py` otomatis membuka browser (matikan dengan `SILAB_BUKA_BROWSER=0`).
- Link publik sementara: pasang `cloudflared`, atur `SECRET_KEY`, buat akun dengan `tambah-user`, lalu
  `SILAB_PUBLIC=1 python app.py`. Link `https://....trycloudflare.com` tercetak di terminal.
  Tidak boleh digabung dengan `SILAB_DEV=1`.

## Produksi
```
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export DB_PATH=/path/ke/silab.db
flask --app app tambah-user laboran1 "Nama Laboran" laboran     # minta password (min. 8 karakter)
```
- Aplikasi menolak start tanpa `SECRET_KEY`.
- Cookie sesi bertanda `Secure`: jalankan di belakang HTTPS.
- Login dibatasi 5 percobaan gagal per username+IP dalam 10 menit.

## Fitur
Login per peran, daftar alat, jadwal, pengajuan (H-2), cek bentrok ruang dan alat,
persetujuan (alasan wajib saat menolak, tanggal lewat tidak bisa disetujui), pengembalian
(alat tidak lengkap atau tidak baik otomatis ditandai `rusak` sampai laboran mengubahnya).

## Tes
`SILAB_DEV=1 python -m unittest discover tests`

## Belum dibuat
Persetujuan dosen, paket survei, perawatan, laporan, QR, notifikasi.

## V4 — Administrator
Peran `admin` mempunyai dashboard, pengelolaan akun, inventaris alat dan ruang,
seluruh riwayat, serta akses persetujuan/pengembalian. Admin dibuat melalui terminal;
tidak ada password admin bawaan. Akun pengguna biasa dapat dibuat melalui dashboard.
Akun nonaktif tidak dapat login. Akun admin sendiri tidak dapat dinonaktifkan atau
diturunkan perannya melalui dashboard. Akun tidak dihapus agar riwayat terpelihara.
Alat/ruang yang dirujuk riwayat tidak dapat dihapus.

### Windows PowerShell — jalankan dari folder silab
```powershell
python -m pip install -r requirements.txt
$env:SILAB_DEV = "1"
python -m flask --app app tambah-user admin "Administrator" admin
python app.py
```
Masukkan password pribadi minimal 8 karakter ketika diminta (dua kali). Login
sebagai `admin` di http://127.0.0.1:5000. Jangan jalankan perintah tambah-user lagi
jika akun admin sudah dibuat. Untuk pengujian: `python -m unittest discover tests`.
Mode DEV dan akun demo hanya untuk lokal, bukan internet.

### Upgrade dari v3
Matikan aplikasi lama, cadangkan `silab.db` (atau database sesuai `DB_PATH`),
kemudian salin database lama ke folder v4 sebelum menjalankan perintah Flask.
Migrasi otomatis mempertahankan ID pengguna dan relasi. Simpan cadangan asli
sampai pengujian selesai. ZIP distribusi tidak memuat database atau password admin.
