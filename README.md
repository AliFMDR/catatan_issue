# Catatan Issue Pribadi — Local Flask + SQLite

Aplikasi web lokal untuk catatan pribadi. Tidak memakai Google Cloud, Apps Script, Service Account, atau koneksi internet untuk menyimpan catatan.

## Fitur
- Input Channel, Nama Nasabah, Jenis Device, No. Handphone, Priority, Deskripsi.
- Upload gambar/video capture (maksimal 50 MB).
- Data tersimpan ke SQLite (`catatan_issue.db`).
- File bukti tersimpan di folder `uploads`.
- Menampilkan 10 catatan terbaru.
- Hapus catatan.
- Export semua catatan ke Excel.

## Persiapan
1. Extract ZIP ke folder yang mudah ditemukan, misalnya `D:\\CatatanIssue`.
2. Pastikan Python 3.10 atau lebih baru terpasang.
3. Buka CMD di folder hasil extract: klik address bar File Explorer, ketik `cmd`, tekan Enter.

## Instalasi (Windows)
```powershell
python --version
python -m venv venv
venv\\Scripts\\activate
pip install -r requirements.txt
```

Jika `python` tidak dikenali, install Python dari https://www.python.org/downloads/ dan centang **Add Python to PATH**, lalu buka ulang CMD.

## Jalankan aplikasi
```powershell
python app.py
```
Buka browser di:
`http://127.0.0.1:5000`

Biarkan jendela CMD tetap terbuka selama aplikasi digunakan. Untuk menghentikan aplikasi tekan `Ctrl + C`.

## Penyimpanan dan backup
- Database: `catatan_issue.db`
- Lampiran: folder `uploads`
- Backup: tutup aplikasi, lalu copy file database dan folder uploads ke drive lain secara berkala.
- Jangan menghapus `catatan_issue.db` atau folder `uploads` jika ingin mempertahankan catatan dan lampiran.

## Catatan
Aplikasi hanya bind ke `127.0.0.1`, sehingga hanya bisa dibuka dari laptop yang menjalankannya. Data tersimpan lokal dan tidak otomatis tersinkron ke Google atau perangkat lain.
# catatan_issue
