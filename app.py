from dotenv import load_dotenv

load_dotenv()

import os
import re
import json
import sqlite3
import unicodedata
from datetime import datetime
from io import BytesIO
from collections import Counter, defaultdict
from recurring_detector import recurring_bp

import pandas as pd
from flask import (
    Flask, render_template, request, redirect,
    url_for, flash, send_from_directory, send_file
)
from werkzeug.utils import secure_filename


app = Flask(__name__)

# Telegram Inbox blueprint (fitur tambahan; route lama tetap dipertahankan).
from telegram_web import telegram_bp
app.register_blueprint(telegram_bp)
from recurring_detector import recurring_bp
app.register_blueprint(recurring_bp)

app.secret_key = os.getenv(
    "FLASK_SECRET_KEY",
    "catatan-issue-secret-key"
)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DB_PATH = os.path.join(BASE_DIR, "catatan_issue.db")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

ALLOWED_EXTENSIONS = {
    "png", "jpg", "jpeg", "gif", "webp",
    "mp4", "mov", "avi", "mkv", "webm",
    "3gp", "m4v"
}


# ==================================================
# DATABASE
# ==================================================

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def get_columns(conn):
    return {
        row["name"]
        for row in conn.execute(
            "PRAGMA table_info(notes)"
        ).fetchall()
    }


def init_db():
    conn = get_db()

    conn.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT,
            channel TEXT,
            customer_name TEXT,
            device_type TEXT,
            phone TEXT,
            priority TEXT,
            description TEXT,
            attachment TEXT
        )
    """)

    columns = get_columns(conn)

    migrations = {
        "device_detail": "TEXT",
        "feature": "TEXT",
        "status": "TEXT DEFAULT 'Belum Solved'",
        "action_solved": "TEXT",
        "solved_at": "TEXT"
    }

    for column, column_type in migrations.items():
        if column not in columns:
            conn.execute(
                f"ALTER TABLE notes ADD COLUMN {column} {column_type}"
            )

    conn.execute("""
        UPDATE notes
        SET status = 'Belum Solved'
        WHERE status IS NULL OR status = ''
    """)

    conn.commit()
    conn.close()


# ==================================================
# HELPER
# ==================================================

def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower()
        in ALLOWED_EXTENSIONS
    )


def parse_attachments(value):
    if not value:
        return []

    try:
        parsed = json.loads(value)

        if isinstance(parsed, list):
            return [
                item for item in parsed
                if isinstance(item, str) and item
            ]

        if isinstance(parsed, str):
            return [parsed]

    except (json.JSONDecodeError, TypeError):
        return [value]

    return []


def save_attachments(files):
    saved_files = []

    for file in files:
        if not file or not file.filename:
            continue

        if not allowed_file(file.filename):
            raise ValueError(
                f"Format file tidak didukung: {file.filename}"
            )

        original_name = secure_filename(file.filename)

        if not original_name:
            raise ValueError("Nama file tidak valid.")

        timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
        filename = f"{timestamp}_{original_name}"

        destination = os.path.join(UPLOAD_FOLDER, filename)
        file.save(destination)

        saved_files.append(filename)

    return saved_files


def get_note(note_id):
    conn = get_db()

    note = conn.execute(
        "SELECT * FROM notes WHERE id = ?",
        (note_id,)
    ).fetchone()

    conn.close()
    return note


def parse_datetime(value):
    if not value:
        return None

    try:
        return datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None


def get_root_cause(description):
    text = (description or "").lower()

    categories = {
        "Login / Authentication": [
            "login", "password", "otp", "authentication",
            "token", "session", "force close"
        ],
        "Transaction": [
            "transaksi", "transaction", "transfer",
            "payment", "debit", "kredit", "saldo"
        ],
        "Registration / Onboarding": [
            "registrasi", "register", "aktivasi",
            "onboarding", "pendaftaran"
        ],
        "Notification": [
            "notifikasi", "notification", "email",
            "sms", "push"
        ],
        "System / Error": [
            "error", "timeout", "server", "system",
            "connection", "database", "crash"
        ]
    }

    for category, keywords in categories.items():
        if any(keyword in text for keyword in keywords):
            return category

    return "Other"


# ==================================================
# SMART INPUT - NORMALISASI TEKS
# ==================================================

def normalize_smart_text(raw_text):
    """
    Membersihkan karakter Unicode yang sering muncul
    ketika teks disalin dari WhatsApp.
    """

    text = unicodedata.normalize("NFKC", raw_text or "")

    # Hilangkan karakter zero-width dan bidi control.
    text = re.sub(
        r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]",
        "",
        text
    )

    # Samakan karakter spasi.
    text = re.sub(
        r"[\u00a0\u202f\u2007]",
        " ",
        text
    )

    # Samakan berbagai karakter tanda hubung.
    text = re.sub(
        r"[\u2010-\u2015\u2212]",
        "-",
        text
    )

    return text.strip()


def _smart_extract_label(text, labels):
    """
    Mengambil nilai satu baris berdasarkan label.
    """

    for label in labels:
        pattern = (
            r"(?im)^\s*"
            + re.escape(label)
            + r"\s*[:=]\s*(.*?)\s*$"
        )

        match = re.search(pattern, text)

        if match:
            return match.group(1).strip(" \t\r\n,;")

    return ""


def _smart_extract_multiline(text, labels):
    """
    Mengambil deskripsi beserta baris lanjutan.
    Berhenti ketika menemukan label field berikutnya.
    """

    known_labels = [
        "channel",
        "kanal",
        "nama nasabah",
        "nasabah",
        "customer name",
        "customer",
        "nama customer",
        "jenis device",
        "device type",
        "device",
        "detail device",
        "device detail",
        "tipe device",
        "model device",
        "nomor hp",
        "no hp",
        "no. hp",
        "nomor handphone",
        "no. handphone",
        "phone",
        "handphone",
        "priority",
        "prioritas",
        "severity",
        "fitur",
        "feature",
        "deskripsi issue",
        "deskripsi",
        "kronologi",
        "description",
        "permasalahan",
        "issue"
    ]

    label_pattern = "|".join(
        re.escape(label)
        for label in sorted(
            known_labels,
            key=len,
            reverse=True
        )
    )

    for label in labels:
        pattern = (
            r"(?ims)^\s*"
            + re.escape(label)
            + r"\s*[:=]\s*(.*?)"
            + r"(?=^\s*(?:"
            + label_pattern
            + r")\s*[:=]|\Z)"
        )

        match = re.search(pattern, text)

        if match:
            return match.group(1).strip()

    return ""


def normalize_phone(value):
    """
    Membersihkan nomor telepon dari karakter WhatsApp.
    Tetap mempertahankan format nomor yang terbaca.
    """

    value = normalize_smart_text(value)

    value = re.sub(
        r"[^\d+]",
        "",
        value
    )

    return value


# ==================================================
# SMART INPUT - EKSTRAKSI TEKS LOKAL
# ==================================================

def parse_smart_input(raw_text):

    text = normalize_smart_text(raw_text)

    if not text:
        return {}

    # CHANNEL
    channel = _smart_extract_label(
        text,
        ["channel", "kanal"]
    )

    if not channel:
        match = re.search(
            r"\b(MOBILE BANKING|INTERNET BANKING|MB|IB|ATM|CRM|PORTAL|QRIS|VA)\b",
            text,
            re.I
        )

        if match:
            channel = match.group(1).upper()

            channel = {
                "MOBILE BANKING": "MB",
                "INTERNET BANKING": "IB"
            }.get(channel, channel)

    # NAMA NASABAH
    customer_name = _smart_extract_label(
        text,
        [
            "nama nasabah",
            "nasabah",
            "customer name",
            "customer",
            "nama customer"
        ]
    )

    # NOMOR HANDPHONE
    phone = _smart_extract_label(
        text,
        [
            "nomor hp",
            "no hp",
            "no. hp",
            "nomor handphone",
            "no. handphone",
            "phone",
            "handphone"
        ]
    )

    if phone:
        phone = normalize_phone(phone)

    if not phone:
        phone_match = re.search(
            r"(?<!\d)(?:\+62|62|0)[\s\-().]*8"
            r"(?:[\s\-().]*\d){7,12}(?!\d)",
            text
        )

        if phone_match:
            phone = normalize_phone(
                phone_match.group(0)
            )

    # DEVICE
    device_type = _smart_extract_label(
        text,
        [
            "jenis device",
            "device type",
            "device"
        ]
    )

    device_detail = _smart_extract_label(
        text,
        [
            "detail device",
            "device detail",
            "tipe device",
            "model device"
        ]
    )

    device_context = (
        device_type + " " + device_detail
    ).lower()

    if re.search(r"\b(iphone|ipad|ios)\b", device_context):
        device_type = "iOS"

    elif re.search(
        r"\b(android|samsung|xiaomi|redmi|oppo|vivo|realme)\b",
        device_context
    ):
        device_type = "Android"

    elif re.search(r"\batm\b", device_context):
        device_type = "ATM"

    elif re.search(
        r"\b(windows|laptop|desktop|pc)\b",
        device_context
    ):
        device_type = "PC"

    elif re.search(
        r"\b(browser|website|chrome|web)\b",
        device_context
    ):
        device_type = "Web"

    # PRIORITY
    priority_text = _smart_extract_label(
        text,
        ["priority", "prioritas", "severity"]
    ).lower()

    if re.search(r"\b(critical|kritis|urgent)\b", priority_text):
        priority = "Critical"

    elif re.search(r"\b(high|tinggi)\b", priority_text):
        priority = "High"

    elif re.search(r"\b(low|rendah)\b", priority_text):
        priority = "Low"

    elif re.search(r"\b(medium|normal|sedang)\b", priority_text):
        priority = "Medium"

    else:
        priority = ""

    # FEATURE / FITUR
    feature = _smart_extract_label(
        text,
        ["fitur", "feature"]
    )

    # DESKRIPSI MULTI-BARIS
    description = _smart_extract_multiline(
        text,
        [
            "deskripsi issue",
            "deskripsi",
            "kronologi",
            "description",
            "permasalahan",
            "issue"
        ]
    )

    if not description:
        description = text

    return {
        "channel": channel,
        "customer_name": customer_name,
        "device_type": device_type,
        "device_detail": device_detail,
        "phone": phone,
        "priority": priority,
        "feature": feature,
        "description": description
    }


@app.route("/smart_parse", methods=["POST"])
def smart_parse():

    payload = request.get_json(silent=True) or {}

    raw_text = payload.get("text", "")

    if not isinstance(raw_text, str) or not raw_text.strip():
        return {
            "success": False,
            "message": "Tempelkan teks issue terlebih dahulu."
        }, 400

    if len(raw_text) > 20000:
        return {
            "success": False,
            "message": "Teks terlalu panjang. Maksimal 20.000 karakter."
        }, 400

    extracted = parse_smart_input(raw_text)

    filled_count = sum(
        bool(value)
        for value in extracted.values()
    )

    return {
        "success": True,
        "data": extracted,
        "filled_count": filled_count,
        "message": (
            f"{filled_count} field dikenali. "
            "Periksa preview sebelum diterapkan."
        )
    }
    # ==================================================
# SMART INPUT POPUP
# ==================================================

@app.after_request
def inject_smart_input_popup(response):

    if (
        request.endpoint != "index"
        or request.method != "GET"
        or response.status_code != 200
        or "text/html" not in (response.mimetype or "")
    ):
        return response

    try:
        html = response.get_data(as_text=True)

        if (
            'id="smartInputModal"' in html
            or "</body>" not in html.lower()
        ):
            return response

        popup = r"""
<style>
#smartInputButton {
    position: fixed;
    right: 26px;
    bottom: 24px;
    z-index: 9000;
    border: 0;
    border-radius: 30px;
    padding: 13px 19px;
    background: #2563eb;
    color: white;
    font-weight: 700;
    font-size: 13px;
    cursor: pointer;
    box-shadow: 0 7px 22px #1d4ed855;
}

#smartInputModal {
    display: none;
    position: fixed;
    inset: 0;
    z-index: 9001;
    background: rgba(15,23,42,.58);
    padding: 18px;
    align-items: center;
    justify-content: center;
    font-family: "Segoe UI", Arial, sans-serif;
}

#smartInputModal.show {
    display: flex;
}

#smartInputModal .si-dialog {
    width: min(850px,100%);
    max-height: 92vh;
    overflow: auto;
    background: white;
    border-radius: 15px;
    padding: 22px;
    color: #172033;
    box-shadow: 0 20px 60px #0003;
}

#smartInputModal .si-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
}

#smartInputModal h2 {
    font-size: 19px;
    margin: 0;
}

#smartInputModal .si-muted {
    font-size: 12px;
    line-height: 1.6;
    color: #718096;
    margin: 8px 0 15px;
}

#smartInputModal textarea,
#smartInputModal input,
#smartInputModal select {
    width: 100%;
    box-sizing: border-box;
    border: 1px solid #dce2eb;
    border-radius: 8px;
    padding: 10px;
    font: 13px "Segoe UI", Arial, sans-serif;
    background: white;
    color: #172033;
}

#smartInputModal textarea {
    min-height: 145px;
    resize: vertical;
}

#smartInputModal .si-actions {
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
    margin-top: 12px;
}

#smartInputModal .si-btn {
    border: 0;
    border-radius: 8px;
    padding: 10px 14px;
    background: #2563eb;
    color: white;
    font-size: 12px;
    font-weight: 700;
    cursor: pointer;
}

#smartInputModal .si-btn.secondary {
    background: #eef2f7;
    color: #334155;
}

#smartInputModal .si-btn.green {
    background: #15803d;
}

#smartInputModal .si-close {
    border: 0;
    border-radius: 8px;
    background: #eef2f7;
    padding: 8px 11px;
    cursor: pointer;
}

#smartInputModal .si-grid {
    display: grid;
    grid-template-columns: repeat(2,minmax(0,1fr));
    gap: 10px;
    margin-top: 12px;
}

#smartInputModal .si-field {
    border: 1px solid #e7edf5;
    background: #f8fafc;
    border-radius: 9px;
    padding: 10px;
    min-width: 0;
}

#smartInputModal .si-field label {
    display: block;
    font-size: 11px;
    font-weight: 700;
    color: #536176;
    margin-bottom: 6px;
}

#smartInputModal .si-message {
    font-size: 12px;
    color: #64748b;
}

@media(max-width:650px) {
    #smartInputModal .si-grid {
        grid-template-columns: 1fr;
    }

    #smartInputButton {
        right: 14px;
        bottom: 14px;
    }
}
</style>

<button id="smartInputButton" type="button">
    ✦ Smart Input
</button>

<div id="smartInputModal"
     aria-modal="true"
     role="dialog"
     aria-labelledby="siTitle">

    <div class="si-dialog">

        <div class="si-header">
            <h2 id="siTitle">✦ Smart Input Catatan Issue</h2>

            <button type="button"
                    class="si-close"
                    id="siClose">
                ✕
            </button>
        </div>

        <p class="si-muted">
            Tempel informasi issue dalam format bebas atau acak.
            Sistem akan mengenali field secara lokal.
            Data tidak dikirim ke layanan AI atau API eksternal.
            Periksa hasil preview sebelum diterapkan.
        </p>

        <label for="siRawText"
               style="font-size:12px;font-weight:700;display:block;margin-bottom:7px">
            Paste teks issue di sini
        </label>

        <textarea id="siRawText"
            placeholder="Contoh: Channel: MB&#10;Nama Nasabah: Budi&#10;Nomor HP: 081234567890&#10;Priority: High&#10;Deskripsi: Tidak bisa login..."></textarea>

        <div class="si-actions">
            <button type="button"
                    class="si-btn"
                    id="siExtract">
                Ekstrak &amp; Preview
            </button>

            <span class="si-message" id="siMessage"></span>
        </div>

        <div id="siPreview" style="display:none">

            <h3 style="font-size:14px;margin:19px 0 4px">
                Preview hasil ekstraksi
            </h3>

            <p class="si-muted">
                Kamu bisa mengubah hasil di bawah ini.
                Belum ada data yang disimpan.
            </p>

            <div class="si-grid" id="siFields"></div>

            <div class="si-actions">
                <button type="button"
                        class="si-btn green"
                        id="siApply">
                    Terapkan ke Form
                </button>

                <button type="button"
                        class="si-btn secondary"
                        id="siCancel">
                    Batal
                </button>
            </div>

        </div>
    </div>
</div>

<script>
(function() {
    const modal = document.getElementById("smartInputModal");

    const fieldDefs = [
        ["channel", "Channel", "text"],
        ["customer_name", "Nama Nasabah", "text"],
        ["device_type", "Jenis Device", "select"],
        ["device_detail", "Detail Device", "text"],
        ["phone", "Nomor Handphone", "text"],
        ["priority", "Priority", "priority"],
        ["feature", "Fitur", "text"],
        ["description", "Deskripsi Issue", "textarea"]
    ];

    const byId = id => document.getElementById(id);

    function closeModal() {
        modal.classList.remove("show");
    }

    byId("smartInputButton").addEventListener("click", () => {
        modal.classList.add("show");
    });

    byId("siClose").addEventListener("click", closeModal);
    byId("siCancel").addEventListener("click", closeModal);

    modal.addEventListener("click", event => {
        if (event.target === modal) closeModal();
    });

    document.addEventListener("keydown", event => {
        if (event.key === "Escape") closeModal();
    });

    byId("siExtract").addEventListener("click", async () => {
        const raw = byId("siRawText").value.trim();

        if (!raw) {
            byId("siMessage").textContent =
                "Tempelkan teks issue terlebih dahulu.";
            return;
        }

        byId("siMessage").textContent = "Sedang mengekstrak...";
        byId("siPreview").style.display = "none";

        try {
            const response = await fetch("/smart_parse", {
                method: "POST",
                headers: {
                    "Content-Type": "application/json"
                },
                body: JSON.stringify({text: raw})
            });

            const result = await response.json();

            if (!response.ok || !result.success) {
                throw new Error(
                    result.message || "Ekstraksi gagal."
                );
            }

            const container = byId("siFields");
            container.innerHTML = "";

            fieldDefs.forEach(([key, label, type]) => {
                const box = document.createElement("div");
                box.className = "si-field";

                const lab = document.createElement("label");
                lab.textContent = label;
                box.appendChild(lab);

                let input;

                if (type === "textarea") {
                    input = document.createElement("textarea");
                    input.rows = 4;

                } else if (
                    type === "select" ||
                    type === "priority"
                ) {
                    input = document.createElement("select");

                    const values = type === "select"
                        ? ["", "Android", "iOS", "Web", "ATM", "PC", "Lainnya"]
                        : ["", "Low", "Medium", "High", "Critical"];

                    values.forEach(value => {
                        const option = document.createElement("option");
                        option.value = value;
                        option.textContent = value || "-- Tidak terdeteksi --";
                        input.appendChild(option);
                    });

                } else {
                    input = document.createElement("input");
                    input.type = "text";
                }

                input.dataset.smartField = key;
                input.value = result.data[key] || "";

                box.appendChild(input);
                container.appendChild(box);
            });

            byId("siPreview").style.display = "block";
            byId("siMessage").textContent = result.message;

        } catch (error) {
            byId("siMessage").textContent = error.message;
        }
    });

    byId("siApply").addEventListener("click", () => {
        const form = document.getElementById("addForm");

        if (!form) {
            alert("Form tambah issue tidak ditemukan.");
            return;
        }

        form.style.display = "block";

        const toggle = document.getElementById("toggleButton");
        if (toggle) toggle.textContent = "Tutup Form";

        let applied = 0;
        const notFound = [];

        fieldDefs.forEach(([key, label]) => {
            const preview = document.querySelector(
                '[data-smart-field="' + key + '"]'
            );

            const target = form.querySelector(
                '[name="' + key + '"]'
            );

            if (!preview) return;

            if (!target) {
                notFound.push(label);
                return;
            }

            target.value = preview.value;

            target.dispatchEvent(
                new Event("input", {bubbles: true})
            );

            target.dispatchEvent(
                new Event("change", {bubbles: true})
            );

            applied++;
        });

        form.scrollIntoView({
            behavior: "smooth",
            block: "start"
        });

        closeModal();

        alert(
            applied +
            " field diterapkan ke form. Periksa data lalu klik Simpan Catatan." +
            (notFound.length
                ? "\nField tidak ditemukan: " + notFound.join(", ")
                : "")
        );
    });
})();
</script>
"""

        html = re.sub(
            r"</body\s*>",
            lambda match: popup + match.group(0),
            html,
            count=1,
            flags=re.I
        )

        response.set_data(html)

    except Exception:
        app.logger.exception(
            "Gagal menyisipkan Smart Input popup"
        )

    return response
    # ==================================================
# HALAMAN UTAMA
# ==================================================

@app.route("/", methods=["GET", "POST"])
def index():

    if request.method == "POST":

        channel = request.form.get("channel", "").strip()
        customer_name = request.form.get("customer_name", "").strip()
        device_type = request.form.get("device_type", "").strip()
        device_detail = request.form.get("device_detail", "").strip()
        phone = request.form.get("phone", "").strip()
        priority = request.form.get("priority", "Medium").strip()
        feature = request.form.get("feature", "").strip()
        description = request.form.get("description", "").strip()

        if not description:
            flash("Deskripsi issue wajib diisi.", "error")
            return redirect(url_for("index"))

        uploaded_files = request.files.getlist("attachment")

        uploaded_files = [
            file for file in uploaded_files
            if file and file.filename
        ]

        saved_files = []

        try:
            saved_files = save_attachments(uploaded_files)

        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("index"))

        attachment_data = (
            json.dumps(saved_files, ensure_ascii=False)
            if saved_files else None
        )

        created_at = datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        conn = get_db()

        conn.execute("""
            INSERT INTO notes (
                created_at,
                channel,
                customer_name,
                device_type,
                device_detail,
                phone,
                priority,
                feature,
                description,
                attachment,
                status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            created_at,
            channel,
            customer_name,
            device_type,
            device_detail,
            phone,
            priority,
            feature,
            description,
            attachment_data,
            "Belum Solved"
        ))

        conn.commit()
        conn.close()

        flash(
            f"Catatan berhasil ditambahkan dengan {len(saved_files)} lampiran.",
            "success"
        )

        return redirect(url_for("index"))

    keyword = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()

    conn = get_db()

    query = "SELECT * FROM notes WHERE 1=1"
    params = []

    if keyword:
        query += """
            AND (
                customer_name LIKE ?
                OR channel LIKE ?
                OR device_type LIKE ?
                OR device_detail LIKE ?
                OR phone LIKE ?
                OR feature LIKE ?
                OR description LIKE ?
            )
        """

        search_value = f"%{keyword}%"
        params.extend([search_value] * 7)

    if status_filter in ["Solved", "Belum Solved"]:
        query += " AND status = ?"
        params.append(status_filter)

    query += " ORDER BY id DESC"

    notes = conn.execute(query, params).fetchall()

    total = conn.execute(
        "SELECT COUNT(*) FROM notes"
    ).fetchone()[0]

    solved = conn.execute(
        "SELECT COUNT(*) FROM notes WHERE status = 'Solved'"
    ).fetchone()[0]

    unsolved = conn.execute(
        "SELECT COUNT(*) FROM notes WHERE status = 'Belum Solved'"
    ).fetchone()[0]

    conn.close()

    return render_template(
        "index.html",
        notes=notes,
        total=total,
        solved=solved,
        unsolved=unsolved,
        keyword=keyword,
        status_filter=status_filter
    )


# ==================================================
# DETAIL ISSUE
# ==================================================

@app.route("/detail/<int:note_id>")
def detail(note_id):

    note = get_note(note_id)

    if note is None:
        flash("Catatan tidak ditemukan.", "error")
        return redirect(url_for("index"))

    attachments = parse_attachments(note["attachment"])

    return render_template(
        "detail.html",
        note=note,
        attachments=attachments
    )


# ==================================================
# UPDATE STATUS
# ==================================================

@app.route("/update_status/<int:note_id>", methods=["POST"])
def update_status(note_id):

    note = get_note(note_id)

    if note is None:
        flash("Catatan tidak ditemukan.", "error")
        return redirect(url_for("index"))

    new_status = request.form.get("status", "").strip()
    action_solved = request.form.get("action_solved", "").strip()

    if new_status not in ["Solved", "Belum Solved"]:
        flash("Status tidak valid.", "error")
        return redirect(url_for("detail", note_id=note_id))

    conn = get_db()

    if new_status == "Solved":

        if not action_solved:
            conn.close()
            flash("Action Solved wajib diisi.", "error")
            return redirect(url_for("detail", note_id=note_id))

        solved_at = datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        conn.execute("""
            UPDATE notes
            SET status = ?,
                action_solved = ?,
                solved_at = ?
            WHERE id = ?
        """, (
            "Solved",
            action_solved,
            solved_at,
            note_id
        ))

    else:
        conn.execute("""
            UPDATE notes
            SET status = ?,
                action_solved = NULL,
                solved_at = NULL
            WHERE id = ?
        """, (
            "Belum Solved",
            note_id
        ))

    conn.commit()
    conn.close()

    flash("Status catatan berhasil diperbarui.", "success")

    return redirect(url_for("detail", note_id=note_id))


# ==================================================
# DASHBOARD
# ==================================================

@app.route("/dashboard")
def dashboard():

    conn = get_db()

    notes = conn.execute("""
        SELECT *
        FROM notes
        ORDER BY id ASC
    """).fetchall()

    recent_notes = conn.execute("""
        SELECT *
        FROM notes
        ORDER BY id DESC
        LIMIT 5
    """).fetchall()

    conn.close()

    notes = [dict(note) for note in notes]

    total = len(notes)

    solved_notes = [
        note for note in notes
        if note.get("status") == "Solved"
    ]

    unsolved_notes = [
        note for note in notes
        if note.get("status") != "Solved"
    ]

    solved = len(solved_notes)
    unsolved = len(unsolved_notes)

    status_data = {
        "Solved": solved,
        "Belum Solved": unsolved
    }

    severity_data = {
        "High": 0,
        "Medium": 0,
        "Low": 0
    }

    for note in notes:
        priority = (note.get("priority") or "Medium").title()

        if priority in severity_data:
            severity_data[priority] += 1

    channel_data = Counter(
        note.get("channel") or "Other"
        for note in notes
    )

    root_cause_data = Counter(
        get_root_cause(note.get("description"))
        for note in notes
    )

    # Data tiket per kategori untuk panel pengelompokan Root Cause.
    root_cause_issues = defaultdict(list)
    for note in notes:
        category = get_root_cause(note.get("description"))
        root_cause_issues[category].append({
            "id": note.get("id"),
            "description": note.get("description") or "",
            "action_solved": note.get("action_solved") or "",
            "status": note.get("status") or "Belum Solved",
            "priority": note.get("priority") or "Medium",
            "channel": note.get("channel") or "-",
            "created_at": note.get("created_at") or "-"
        })

    trend_counter = defaultdict(
        lambda: {
            "created": 0,
            "solved": 0
        }
    )

    for note in notes:

        created_date = (note.get("created_at") or "")[:10]

        if created_date:
            trend_counter[created_date]["created"] += 1

        solved_date = (note.get("solved_at") or "")[:10]

        if solved_date:
            trend_counter[solved_date]["solved"] += 1

    trend_dates = sorted(trend_counter.keys())[-30:]

    trend_created = [
        trend_counter[date]["created"]
        for date in trend_dates
    ]

    trend_solved = [
        trend_counter[date]["solved"]
        for date in trend_dates
    ]

    mttr_values = []

    mttr_by_priority = {
        "High": [],
        "Medium": [],
        "Low": []
    }

    for note in solved_notes:

        created = parse_datetime(note.get("created_at"))
        solved_time = parse_datetime(note.get("solved_at"))

        if not created or not solved_time:
            continue

        duration = (
            solved_time - created
        ).total_seconds() / 3600

        if duration < 0:
            continue

        mttr_values.append(duration)

        priority = (note.get("priority") or "Medium").title()

        if priority in mttr_by_priority:
            mttr_by_priority[priority].append(duration)

    mttr_average = (
        sum(mttr_values) / len(mttr_values)
        if mttr_values else None
    )

    mttr_priority_average = {}

    for priority, values in mttr_by_priority.items():
        mttr_priority_average[priority] = (
            sum(values) / len(values)
            if values else None
        )

    chart_data = {
        "status": status_data,
        "severity": severity_data,
        "channel": dict(channel_data),
        "root_cause": dict(root_cause_data),
        "root_cause_issues": dict(root_cause_issues),
        "trend": {
            "labels": trend_dates,
            "created": trend_created,
            "solved": trend_solved
        },
        "mttr": {
            "average": mttr_average,
            "by_priority": mttr_priority_average
        }
    }

    return render_template(
        "dashboard.html",
        total=total,
        solved=solved,
        unsolved=unsolved,
        recent_notes=recent_notes,
        chart_data=chart_data
    )
    # ==================================================
# UPLOAD FILE
# ==================================================

@app.route("/uploads/<path:filename>")
def uploaded_file(filename):

    return send_from_directory(
        UPLOAD_FOLDER,
        filename
    )


# ==================================================
# EXPORT EXCEL
# ==================================================

@app.route("/export")
def export_excel():

    conn = get_db()

    rows = conn.execute("""
        SELECT
            id,
            created_at,
            channel,
            customer_name,
            device_type,
            device_detail,
            phone,
            priority,
            feature,
            description,
            status,
            action_solved,
            solved_at,
            attachment
        FROM notes
        ORDER BY id DESC
    """).fetchall()

    conn.close()

    data = []

    for row in rows:
        item = dict(row)

        item["attachment"] = "; ".join(
            parse_attachments(item.get("attachment"))
        )

        data.append(item)

    columns = [
        "id",
        "created_at",
        "channel",
        "customer_name",
        "device_type",
        "device_detail",
        "phone",
        "priority",
        "feature",
        "description",
        "status",
        "action_solved",
        "solved_at",
        "attachment"
    ]

    df = pd.DataFrame(data, columns=columns)

    output = BytesIO()

    with pd.ExcelWriter(output, engine="openpyxl") as writer:

        df.to_excel(
            writer,
            index=False,
            sheet_name="Catatan Issue"
        )

        worksheet = writer.sheets["Catatan Issue"]

        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions

        for column_cells in worksheet.columns:

            max_length = 0
            column_letter = column_cells[0].column_letter

            for cell in column_cells:
                value = (
                    str(cell.value)
                    if cell.value is not None
                    else ""
                )

                max_length = max(max_length, len(value))

            worksheet.column_dimensions[column_letter].width = min(
                max_length + 3,
                50
            )

    output.seek(0)

    filename = (
        "catatan_issue_"
        + datetime.now().strftime("%Y%m%d_%H%M%S")
        + ".xlsx"
    )

    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        )
    )


# ==================================================
# DELETE ISSUE
# ==================================================

@app.route("/delete/<int:note_id>", methods=["POST"])
def delete_note(note_id):

    note = get_note(note_id)

    if note is None:
        flash("Catatan tidak ditemukan.", "error")
        return redirect(url_for("index"))

    conn = get_db()

    # Hapus file lampiran yang terkait dengan catatan.
    for filename in parse_attachments(note["attachment"]):
        file_path = os.path.join(UPLOAD_FOLDER, filename)

        if os.path.isfile(file_path):
            try:
                os.remove(file_path)
            except OSError:
                app.logger.exception(
                    "Gagal menghapus lampiran %s",
                    filename
                )

    conn.execute(
        "DELETE FROM notes WHERE id = ?",
        (note_id,)
    )

    remaining = conn.execute(
        "SELECT COUNT(*) FROM notes"
    ).fetchone()[0]

    if remaining == 0:
        conn.execute(
            "DELETE FROM sqlite_sequence WHERE name = 'notes'"
        )

    conn.commit()
    conn.close()

    flash("Catatan berhasil dihapus.", "success")

    return redirect(url_for("index"))


# ==================================================
# ERROR HANDLER
# ==================================================

@app.errorhandler(413)
def file_too_large(error):

    flash(
        "Total ukuran lampiran melebihi batas 200 MB.",
        "error"
    )

    return redirect(url_for("index"))


# ==================================================
# RUN
# ==================================================

if __name__ == "__main__":

    init_db()

    app.run(debug=True)