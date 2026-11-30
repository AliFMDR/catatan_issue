import os, json, uuid, shutil
from pathlib import Path
from datetime import datetime
from flask import Blueprint, current_app, request, jsonify, render_template, redirect, url_for, flash, abort
from werkzeug.utils import secure_filename

telegram_bp = Blueprint("telegram", __name__)
ALLOWED = {"png", "jpg", "jpeg", "gif", "webp", "mp4", "mov", "avi", "mkv", "webm", "3gp", "m4v"}


def staging_dir():
    path = Path(current_app.root_path) / "telegram_staging"
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_draft(draft_id):
    if not draft_id or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in draft_id):
        return None
    path = staging_dir() / f"{draft_id}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        current_app.logger.exception("Gagal membaca draft Telegram %s", draft_id)
        return None


def write_draft(data):
    (staging_dir() / f"{data['id']}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def remove_draft(draft):
    folder = staging_dir() / draft["id"]
    if folder.exists():
        shutil.rmtree(folder, ignore_errors=True)
    meta = staging_dir() / f"{draft['id']}.json"
    if meta.exists():
        meta.unlink()


@telegram_bp.post("/telegram/api/drafts")
def telegram_receive_draft():
    expected = os.getenv("FLASK_BOT_SHARED_SECRET", "").strip()
    supplied = request.headers.get("X-Bot-Token", "").strip()
    if not expected or supplied != expected:
        return jsonify(success=False, message="Unauthorized"), 401

    raw_text = request.form.get("text", "").strip()
    if not raw_text and not request.files:
        return jsonify(success=False, message="Pesan teks atau lampiran wajib ada."), 400
    if len(raw_text) > 20000:
        return jsonify(success=False, message="Teks terlalu panjang (maksimal 20.000 karakter)."), 400

    from app import parse_smart_input
    fields = parse_smart_input(raw_text)
    draft_id = uuid.uuid4().hex[:16]
    folder = staging_dir() / draft_id
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    total = 0

    try:
        for item in request.files.getlist("attachments"):
            if not item or not item.filename:
                continue
            original = secure_filename(item.filename)
            ext = original.rsplit(".", 1)[-1].lower() if "." in original else ""
            if ext not in ALLOWED:
                raise ValueError(f"Format lampiran tidak didukung: {original}")
            target = folder / f"{uuid.uuid4().hex[:8]}_{original}"
            item.save(target)
            total += target.stat().st_size
            if total > 200 * 1024 * 1024:
                raise ValueError("Total lampiran melebihi 200 MB.")
            saved.append({"filename": target.name, "original_name": original, "size": target.stat().st_size})

        draft = {
            "id": draft_id,
            "created_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
            "raw_text": raw_text,
            "fields": fields,
            "attachments": saved,
            "source": "Telegram"
        }
        write_draft(draft)
        return jsonify(success=True, draft_id=draft_id, fields=fields, attachments=len(saved), message="Draft diterima. Periksa di halaman Telegram Inbox.")
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify(success=False, message=str(exc)), 400


@telegram_bp.get("/telegram/draft/<draft_id>/media/<path:filename>")
def telegram_draft_media(draft_id, filename):
    from flask import send_from_directory
    draft = read_draft(draft_id)
    if not draft or filename not in {a.get("filename") for a in draft.get("attachments", [])}:
        abort(404)
    return send_from_directory(staging_dir() / draft_id, filename)


@telegram_bp.get("/telegram/inbox")
def telegram_inbox():
    drafts = []
    for meta in staging_dir().glob("*.json"):
        try:
            item = json.loads(meta.read_text(encoding="utf-8"))
            drafts.append(item)
        except Exception:
            current_app.logger.exception("Draft rusak: %s", meta)
    drafts.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return render_template("telegram_inbox.html", drafts=drafts)


@telegram_bp.route("/telegram/draft/<draft_id>", methods=["GET", "POST"])
def telegram_draft_detail(draft_id):
    draft = read_draft(draft_id)
    if not draft:
        flash("Draft tidak ditemukan atau sudah diproses.", "error")
        return redirect(url_for("telegram.telegram_inbox"))

    if request.method == "POST":
        fields = {
            "channel": request.form.get("channel", "").strip(),
            "customer_name": request.form.get("customer_name", "").strip(),
            "device_type": request.form.get("device_type", "").strip(),
            "device_detail": request.form.get("device_detail", "").strip(),
            "phone": request.form.get("phone", "").strip(),
            "priority": request.form.get("priority", "Medium").strip(),
            "feature": request.form.get("feature", "").strip(),
            "description": request.form.get("description", "").strip(),
        }
        if not fields["description"]:
            flash("Deskripsi issue wajib diisi sebelum tiket dibuat.", "error")
            return redirect(url_for("telegram.telegram_draft_detail", draft_id=draft_id))
        if fields["priority"] not in {"Low", "Medium", "High", "Critical"}:
            fields["priority"] = "Medium"

        app = current_app._get_current_object()
        moved = []
        conn = None
        try:
            upload_folder = Path(app.config["UPLOAD_FOLDER"])
            upload_folder.mkdir(parents=True, exist_ok=True)
            draft_folder = staging_dir() / draft_id
            for att in draft.get("attachments", []):
                src = draft_folder / att["filename"]
                if not src.exists():
                    raise ValueError(f"Lampiran hilang: {att.get('original_name', att['filename'])}")
                final_name = f"tg_{datetime.now().strftime('%Y%m%d%H%M%S%f')}_{secure_filename(att.get('original_name') or att['filename'])}"
                dest = upload_folder / final_name
                shutil.move(str(src), str(dest))
                moved.append(final_name)

            import json as _json
            from app import get_db
            conn = get_db()
            created_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("""INSERT INTO notes (created_at, channel, customer_name, device_type, device_detail, phone, priority, feature, description, attachment, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                created_at, fields["channel"], fields["customer_name"], fields["device_type"], fields["device_detail"],
                fields["phone"], fields["priority"], fields["feature"], fields["description"],
                _json.dumps(moved, ensure_ascii=False) if moved else None, "Belum Solved"))
            note_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
            conn.close()
            remove_draft(draft)
            flash(f"Tiket berhasil dibuat dari Telegram: Catatan #{note_id} ({len(moved)} lampiran).", "success")
            return redirect(url_for("detail", note_id=note_id))
        except Exception as exc:
            if conn:
                conn.rollback()
                conn.close()
            for filename in moved:
                try:
                    (Path(app.config["UPLOAD_FOLDER"]) / filename).unlink(missing_ok=True)
                except Exception:
                    pass
            current_app.logger.exception("Gagal membuat tiket dari draft Telegram")
            flash(f"Gagal membuat tiket: {exc}", "error")
            return redirect(url_for("telegram.telegram_draft_detail", draft_id=draft_id))

    return render_template("telegram_draft.html", draft=draft)


@telegram_bp.post("/telegram/draft/<draft_id>/cancel")
def telegram_cancel_draft(draft_id):
    draft = read_draft(draft_id)
    if draft:
        remove_draft(draft)
        flash("Draft Telegram dibatalkan.", "success")
    return redirect(url_for("telegram.telegram_inbox"))
