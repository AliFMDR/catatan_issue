"""Telegram long-polling bridge for the local Catatan Issue Flask app.

Flow: send WhatsApp-copied text and related photo/video files to this bot,
then send /preview. The bot uploads one combined draft to Flask. Review and
confirm it in http://127.0.0.1:5000/telegram/inbox.
"""
import os, time, json, tempfile, pathlib, requests
from dotenv import load_dotenv
load_dotenv()
from collections import defaultdict

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_CHAT_IDS = {x.strip() for x in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if x.strip()}
FLASK_BASE_URL = os.getenv("FLASK_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
SHARED_SECRET = os.getenv("FLASK_BOT_SHARED_SECRET", "").strip()
API = f"https://api.telegram.org/bot{BOT_TOKEN}"

if not BOT_TOKEN:
    raise SystemExit("Isi TELEGRAM_BOT_TOKEN di file .env terlebih dahulu.")
if not ALLOWED_CHAT_IDS:
    raise SystemExit("Isi TELEGRAM_ALLOWED_CHAT_IDS (chat ID pribadi) di file .env terlebih dahulu.")
if not SHARED_SECRET:
    raise SystemExit("Isi FLASK_BOT_SHARED_SECRET di file .env terlebih dahulu.")

sessions = defaultdict(lambda: {"text": [], "files": []})

def tg(method, **kwargs):
    r = requests.post(f"{API}/{method}", data=kwargs, timeout=60)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "Telegram API error"))
    return data["result"]

def send(chat_id, text):
    tg("sendMessage", chat_id=chat_id, text=text)

def download_file(file_id, suggested_name):
    info = tg("getFile", file_id=file_id)
    file_path = info["file_path"]
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    response = requests.get(url, timeout=120)
    response.raise_for_status()
    suffix = pathlib.Path(suggested_name).suffix or pathlib.Path(file_path).suffix
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    tmp.write(response.content); tmp.close()
    return tmp.name, pathlib.Path(suggested_name).name

def handle_media(message, chat_id):
    media = None
    name = None
    if message.get("photo"):
        media = message["photo"][-1]["file_id"]
        name = f"photo_{message['message_id']}.jpg"
    elif message.get("video"):
        media = message["video"]["file_id"]
        name = message["video"].get("file_name") or f"video_{message['message_id']}.mp4"
    elif message.get("document"):
        doc = message["document"]
        name = doc.get("file_name", "attachment")
        if pathlib.Path(name).suffix.lower() not in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp", ".m4v"}:
            send(chat_id, f"File {name} dilewati: hanya foto/video yang didukung.")
            return
        media = doc["file_id"]
    if not media:
        return
    local, display = download_file(media, name)
    sessions[chat_id]["files"].append((local, display))
    caption = message.get("caption", "").strip()
    if caption:
        sessions[chat_id]["text"].append(caption)
    send(chat_id, f"Lampiran diterima: {display}. Kirim lampiran lain atau /preview jika sudah selesai.")

def finalize(chat_id):
    session = sessions[chat_id]
    raw_text = "\n\n".join(x for x in session["text"] if x).strip()
    if not raw_text and not session["files"]:
        send(chat_id, "Belum ada teks atau lampiran. Kirim laporan terlebih dahulu.")
        return
    files = []
    opened = []
    try:
        for path, name in session["files"]:
            fh = open(path, "rb"); opened.append(fh)
            files.append(("attachments", (name, fh, "application/octet-stream")))
        response = requests.post(
            f"{FLASK_BASE_URL}/telegram/api/drafts",
            data={"text": raw_text}, files=files,
            headers={"X-Bot-Token": SHARED_SECRET}, timeout=180
        )
        data = response.json()
        if not response.ok or not data.get("success"):
            raise RuntimeError(data.get("message", "Gagal mengirim draft ke aplikasi."))
        fields = data.get("fields", {})
        summary = [
            "Draft berhasil dikirim ke Catatan Issue.",
            f"Channel: {fields.get('channel') or '-'}",
            f"Nama Nasabah: {fields.get('customer_name') or '-'}",
            f"Jenis Device: {fields.get('device_type') or '-'}",
            f"Detail Device: {fields.get('device_detail') or '-'}",
            f"Nomor Handphone: {fields.get('phone') or '-'}",
            f"Priority: {fields.get('priority') or '-'}",
            f"Feature: {fields.get('feature') or '-'}",
            f"Jumlah lampiran: {data.get('attachments', 0)}",
            "",
            "Buka halaman ini untuk preview/edit lalu Create Ticket:",
            f"{FLASK_BASE_URL}/telegram/inbox",
        ]
        send(chat_id, "\n".join(summary))
        for path, _ in session["files"]:
            try: os.remove(path)
            except OSError: pass
        sessions[chat_id] = {"text": [], "files": []}
    except Exception as exc:
        send(chat_id, f"Gagal membuat draft: {exc}\nData sesi tetap disimpan di bot. Coba /preview lagi setelah aplikasi Flask aktif.")
    finally:
        for fh in opened:
            fh.close()

def main():
    print("Telegram bot aktif. Tekan Ctrl+C untuk berhenti.")
    offset = None
    while True:
        try:
            params = {"timeout": 25}
            if offset is not None: params["offset"] = offset
            result = requests.get(f"{API}/getUpdates", params=params, timeout=35).json()
            if not result.get("ok"):
                raise RuntimeError(result.get("description", "getUpdates gagal"))
            for update in result.get("result", []):
                offset = update["update_id"] + 1
                message = update.get("message") or update.get("edited_message")
                if not message: continue
                chat_id = str(message.get("chat", {}).get("id", ""))
                if chat_id not in ALLOWED_CHAT_IDS:
                    continue
                text = (message.get("text") or "").strip()
                if text.startswith("/start"):
                    send(chat_id, "Bot Catatan Issue siap. Kirim teks laporan WhatsApp, lalu kirim foto/video terkait. Setelah lengkap, ketik /preview untuk membuat draft.")
                elif text.startswith("/preview"):
                    finalize(chat_id)
                elif text.startswith("/cancel"):
                    for path, _ in sessions[chat_id]["files"]:
                        try: os.remove(path)
                        except OSError: pass
                    sessions[chat_id] = {"text": [], "files": []}
                    send(chat_id, "Sesi input dibatalkan.")
                elif message.get("photo") or message.get("video") or message.get("document"):
                    handle_media(message, chat_id)
                elif text:
                    sessions[chat_id]["text"].append(text)
                    send(chat_id, "Teks diterima. Kirim lampiran foto/video jika ada, lalu ketik /preview.")
        except KeyboardInterrupt:
            break
        except Exception as exc:
            print("Polling error:", exc)
            time.sleep(4)

if __name__ == "__main__":
    main()
