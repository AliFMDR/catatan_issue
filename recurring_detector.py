"""Drop-in Recurring Issue Detector blueprint for the existing Catatan Issue Flask app."""
import os, re, json, sqlite3, hashlib
from difflib import SequenceMatcher
from datetime import datetime, timedelta
from pathlib import Path
from collections import defaultdict

import pandas as pd
from flask import Blueprint, current_app, render_template, request, jsonify, redirect, url_for, flash, send_file
from werkzeug.utils import secure_filename

recurring_bp = Blueprint(
    'recurring', __name__, url_prefix='/recurring',
    template_folder='templates'
)


def _db_path():
    return getattr(current_app, 'config', {}).get('DATABASE', None) or os.path.join(current_app.root_path, 'catatan_issue.db')


def _conn():
    c = sqlite3.connect(_db_path())
    c.row_factory = sqlite3.Row
    return c


def _now():
    return datetime.now().astimezone().replace(microsecond=0).isoformat(sep=' ')


def init_recurring_db():
    with _conn() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS recurring_issues (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source TEXT NOT NULL,
          source_id TEXT NOT NULL,
          ticket_id TEXT,
          service_name TEXT NOT NULL DEFAULT 'Unknown',
          error_message TEXT NOT NULL,
          description TEXT,
          action_solved TEXT,
          priority TEXT,
          status TEXT,
          created_at TEXT,
          imported_at TEXT NOT NULL,
          fingerprint TEXT NOT NULL,
          UNIQUE(source, source_id)
        );
        CREATE INDEX IF NOT EXISTS idx_ri_created ON recurring_issues(created_at);
        CREATE INDEX IF NOT EXISTS idx_ri_service ON recurring_issues(service_name);
        CREATE TABLE IF NOT EXISTS recurring_groups (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          pattern TEXT NOT NULL,
          detection_type TEXT NOT NULL,
          service_name TEXT,
          occurrences INTEGER NOT NULL DEFAULT 0,
          first_seen TEXT,
          last_seen TEXT,
          severity TEXT,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS recurring_group_members (
          group_id INTEGER NOT NULL,
          issue_id INTEGER NOT NULL,
          similarity REAL NOT NULL,
          PRIMARY KEY(group_id, issue_id),
          FOREIGN KEY(group_id) REFERENCES recurring_groups(id) ON DELETE CASCADE,
          FOREIGN KEY(issue_id) REFERENCES recurring_issues(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS recurring_import_history (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          filename TEXT NOT NULL,
          imported_at TEXT NOT NULL,
          total_rows INTEGER NOT NULL,
          inserted_rows INTEGER NOT NULL,
          skipped_rows INTEGER NOT NULL,
          error_message TEXT
        );
        ''')
        cols = {r['name'] for r in c.execute('PRAGMA table_info(recurring_issues)').fetchall()}
        if 'action_solved' not in cols:
            c.execute("ALTER TABLE recurring_issues ADD COLUMN action_solved TEXT DEFAULT ''")


def _clean(value):
    """Normalize issue/action text while retaining meaningful Indonesian terms."""
    s = str(value or '').lower()
    s = re.sub(r'https?://\S+', ' ', s)
    s = re.sub(r'\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b', ' ', s)
    s = re.sub(r'\b\d{8,}\b', ' ', s)
    s = re.sub(r'\b[0-9a-f]{8}-[0-9a-f-]{27,}\b', ' ', s)
    s = re.sub(r'\b\d{1,2}[:.]\d{2}(:\d{2})?\b', ' ', s)
    s = re.sub(r'[\{\}\[\]":,]', ' ', s)
    s = re.sub(r'\b(request|response|uri|accountnumber|fromaccountnumber|toaccountnumber|issuerCustomerName|destCustomerName|retrievalReferenceNumber|systemTraceAuditNumber|msgId|amount|currencyCode)\b', ' ', s)
    s = re.sub(r'\b\d+\b', ' ', s)
    s = re.sub(r'[^a-zA-ZÀ-ÿ_ ]', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    # Remove repeated chat/log filler that otherwise dominates similarity.
    fillers = {'izin','ijin','rekan','terima','kasih','mohon','bantuannya','berikut','log','nya','ya','pak','bu','untuk','hal','ini','dari','dengan','yang','dan','pada','telah','dilakukan'}
    words = [w for w in s.split() if w not in fillers and len(w) > 1]
    return ' '.join(words)[:5000]


def _issue_text(row):
    desc = str(row['description'] or row['error_message'] or '')
    m = re.search(r'(?:deskripsi\s*(?:issue)?|description|kendala)\s*[:\-]\s*(.+)', desc, flags=re.I|re.S)
    if m:
        desc = m.group(1)
    text = _clean(desc)
    # Normalize common Indonesian wording into shared issue concepts.
    aliases = [
        (r'login|log in|masuk aplikasi|gagal masuk|tidak bisa masuk|tidak dapat masuk|kelempar', ' login akses akun mobile banking '),
        (r'registrasi|register|daftar|aktivasi|reaktivasi', ' registrasi aktivasi mobile banking '),
        (r'transfer|trx|transaksi antar rekening|sedang diproses|pending|timeout|respcode', ' transfer transaksi pending timeout '),
        (r'deposito|aro|non aro|breakdepo', ' deposito instruksi deposito '),
        (r'onboarding|buka rekening digital|corebanking|core banking', ' onboarding data rekening nasabah '),
        (r'face verification|verifikasi muka|verifikasi wajah', ' verifikasi wajah '),
        (r'qris', ' qris transaksi pembayaran ')
    ]
    for pattern, tag in aliases:
        if re.search(pattern, desc, re.I):
            text += tag
    return text.strip()


def _issue_categories(row):
    raw = _issue_text(row).lower()
    categories = set()
    rules = {
        'login / akses akun': r'login|log in|username|password|kata sandi|id pengguna|kelempar|masuk aplikasi',
        'registrasi / aktivasi': r'registrasi|register|daftar mobile|aktivasi|reaktivasi',
        'transfer / transaksi pending': r'transfer|trx|transaksi antar rekening|sedang diproses|pending|timeout',
        'deposito': r'deposito|aro|non aro|breakdepo|instruksi bunga',
        'onboarding / data rekening': r'onboarding|buka rekening digital|corebanking|core banking',
        'verifikasi wajah': r'face verification|verifikasi muka|verifikasi wajah',
        'qris': r'qris'
    }
    for name, pattern in rules.items():
        if re.search(pattern, raw, re.I):
            categories.add(name)
    return categories


def _action_text(row):
    raw = str(row['action_solved'] or '')
    text = _clean(raw)
    # Action similarity is intentional: retry instructions, log checks, data validation,
    # database updates and escalations are useful recurring operational patterns.
    action_tags = [
        (r'coba kembali|coba lagi|ulang|retry|dicoba kembali', ' action_retry '),
        (r'cek log|periksa log|pengecekan log|dilakukan pengecekan|cek terlebih dahulu', ' action_check_logs '),
        (r'diteruskan|dilanjutkan ke|eskalasi|tim mid|tim foo|tim tencent|vendor', ' action_escalation '),
        (r'screenshot|screen capture|tangkapan layar|bukti error', ' action_request_evidence '),
        (r'database|\bdb\b|update url|disesuaikan dari db|query', ' action_database_update '),
        (r'berhasil|response code 00|respcode.*00|terkirim melalui email', ' action_confirm_success '),
        (r'log.*timeout|respcode.*68|timeout', ' action_timeout_analysis ')
    ]
    for pattern, tag in action_tags:
        if re.search(pattern, raw, re.I):
            text += tag
    return text.strip()


def _action_categories(row):
    raw = str(row['action_solved'] or '')
    labels = set()
    action_tags = [
        (r'coba kembali|coba lagi|ulang|retry|dicoba kembali', 'Instruksi mencoba ulang'),
        (r'cek log|periksa log|pengecekan log|dilakukan pengecekan|cek terlebih dahulu', 'Instruksi cek log'),
        (r'diteruskan|dilanjutkan ke|eskalasi|tim mid|tim foo|tim tencent|vendor', 'Eskalasi ke tim lain'),
        (r'screenshot|screen capture|tangkapan layar|bukti error', 'Meminta bukti/screenshot'),
        (r'database|\bdb\b|update url|disesuaikan dari db|query', 'Update/penyesuaian database'),
        (r'berhasil|response code 00|respcode.*00|terkirim melalui email', 'Konfirmasi berhasil'),
        (r'log.*timeout|respcode.*68|timeout', 'Analisis timeout')
    ]
    for pattern, label in action_tags:
        if re.search(pattern, raw, re.I):
            labels.add(label)
    return labels


def _fingerprint(service, message, created_at):
    raw = '|'.join([str(service).lower(), _clean(message), str(created_at or '')[:16]])
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _insert_issue(c, source, source_id, ticket_id, service, message, description='', priority='', status='', created_at='', action_solved=''):
    message = str(message or description or '').strip()
    if not message:
        return False
    service = str(service or 'Unknown').strip() or 'Unknown'
    created_at = str(created_at or _now())
    fp = _fingerprint(service, message, created_at)
    values = (source, str(source_id), str(ticket_id or ''), service, message,
              str(description or message), str(action_solved or ''), str(priority or ''),
              str(status or ''), created_at, _now(), fp)
    existing = c.execute('SELECT id FROM recurring_issues WHERE source=? AND source_id=?', (source, str(source_id))).fetchone()
    if existing:
        c.execute('''UPDATE recurring_issues SET ticket_id=?,service_name=?,error_message=?,description=?,
                     action_solved=?,priority=?,status=?,created_at=?,fingerprint=? WHERE id=?''',
                  (values[2], values[3], values[4], values[5], values[6], values[7], values[8], values[9], values[11], existing['id']))
        return False
    c.execute('''INSERT INTO recurring_issues
      (source,source_id,ticket_id,service_name,error_message,description,action_solved,priority,status,created_at,imported_at,fingerprint)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''', values)
    return True


def sync_existing_notes():
    """Read existing notes table without altering its schema."""
    c = _conn()
    try:
        cols = {r['name'] for r in c.execute('PRAGMA table_info(notes)').fetchall()}
        if not cols:
            return 0
        rows = c.execute('SELECT * FROM notes ORDER BY id').fetchall()
        added = 0
        for r in rows:
            d = dict(r)
            # Existing app does not have a dedicated service field; use feature, then channel.
            service = d.get('service_name') or d.get('service') or d.get('feature') or d.get('channel') or d.get('device_type') or 'Unknown'
            msg = d.get('error_message') or d.get('description') or ''
            added += int(_insert_issue(c, 'database', d.get('id'), d.get('ticket_id') or d.get('id'), service, msg,
                                       d.get('description') or msg, d.get('priority'), d.get('status'), d.get('created_at'), d.get('action_solved')))
        c.commit()
        return added
    finally:
        c.close()


def _similarity_matrix(texts):
    """TF-IDF cosine similarity; token overlap fallback when sklearn is unavailable."""
    n = len(texts)
    if n == 0:
        return []
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.metrics.pairwise import cosine_similarity
        vec = TfidfVectorizer(ngram_range=(1, 2), min_df=1, max_features=6000, sublinear_tf=True)
        matrix = vec.fit_transform([t if t else 'teks kosong' for t in texts])
        return cosine_similarity(matrix).tolist()
    except Exception:
        sets = [set(t.split()) for t in texts]
        out = [[0.0]*n for _ in range(n)]
        for i in range(n):
            out[i][i] = 1.0
            for j in range(i+1,n):
                sim = len(sets[i] & sets[j]) / max(1, len(sets[i] | sets[j]))
                out[i][j] = out[j][i] = sim
        return out


def _cluster_rows(rows, threshold=0.32, action_threshold=0.25):
    """Create understandable groups by issue category and by repeated operational action."""
    n = len(rows)
    if n < 2:
        return []
    issue_texts = [_issue_text(r) for r in rows]
    action_texts = [_action_text(r) for r in rows]
    issue_sims = _similarity_matrix(issue_texts)
    action_sims = _similarity_matrix(action_texts)
    issue_categories = [_issue_categories(r) for r in rows]

    # Extract the action labels added by _action_text. These intentionally include
    # retry instructions, log checks, evidence requests and escalations.
    action_labels = []
    for text in action_texts:
        action_labels.append({tag.strip() for tag in re.findall(r'action_[a-z_]+', text)})

    groups = []
    used_keys = set()

    def add_group(indices, basis):
        indices = sorted(set(indices))
        if len(indices) < 2:
            return
        key = tuple(indices)
        if key in used_keys:
            return
        used_keys.add(key)
        members = []
        for idx in indices:
            scores = []
            for other in indices:
                if idx == other:
                    continue
                scores.append(max(issue_sims[idx][other], action_sims[idx][other]))
            members.append((idx, max(scores) if scores else 0.5))
        groups.append(members)

    # First: group by a clear shared issue category (login, transfer, deposit, etc.).
    category_names = sorted(set().union(*issue_categories))
    for category in category_names:
        indices = [i for i, cats in enumerate(issue_categories) if category in cats]
        add_group(indices, 'issue:' + category)

    # Second: create separate groups for repeated actions, even when the original
    # complaints differ. Instructions and escalations are valid action similarities.
    action_names = sorted(set().union(*action_labels))
    for action in action_names:
        indices = [i for i, labels in enumerate(action_labels) if action in labels]
        # Only create a distinct action group if there are at least two records.
        add_group(indices, 'action:' + action)

    # Similarity based only on raw text is intentionally conservative; explicit issue
    # categories and action labels above are the primary, explainable grouping signals.

    groups.sort(key=lambda g: len(g), reverse=True)
    return groups


def run_detection(threshold=0.32, min_occurrences=2, window_hours=87600):
    synced = sync_existing_notes()
    c = _conn()
    try:
        cutoff = (datetime.now().astimezone() - timedelta(hours=int(window_hours))).isoformat(sep=' ')
        rows = c.execute('SELECT * FROM recurring_issues WHERE created_at >= ? ORDER BY created_at DESC', (cutoff,)).fetchall()
        # Rebuild groups for the selected rolling window; issue records remain untouched.
        c.execute('DELETE FROM recurring_group_members')
        c.execute('DELETE FROM recurring_groups')
        clusters = _cluster_rows(rows, float(threshold), action_threshold=0.25)
        created = 0
        for cluster in clusters:
            if len(cluster) < int(min_occurrences):
                continue
            members = [rows[i] for i, _ in cluster]
            services = sorted({r['service_name'] for r in members})
            dtype = 'same-service' if len(services) == 1 else 'cross-service'
            service = services[0] if len(services) == 1 else None
            pattern = members[0]['error_message'][:180]
            dates = [str(r['created_at']) for r in members if r['created_at']]
            sev = 'High' if len(cluster) >= 5 else 'Recurring'
            cur = c.execute('''INSERT INTO recurring_groups(pattern,detection_type,service_name,occurrences,first_seen,last_seen,severity,updated_at)
              VALUES(?,?,?,?,?,?,?,?)''', (pattern, dtype, service, len(cluster), min(dates) if dates else '', max(dates) if dates else '', sev, _now()))
            gid = cur.lastrowid
            for idx, similarity in cluster:
                c.execute('INSERT INTO recurring_group_members(group_id,issue_id,similarity) VALUES(?,?,?)', (gid, rows[idx]['id'], similarity))
            created += 1
        c.commit()
        return {'synced': synced, 'scanned': len(rows), 'groups': created, 'window_hours': int(window_hours), 'threshold': float(threshold)}
    finally:
        c.close()


def _get_stats():
    c = _conn()
    try:
        total = c.execute('SELECT COUNT(*) n FROM recurring_issues').fetchone()['n']
        patterns = c.execute('SELECT COUNT(*) n FROM recurring_groups').fetchone()['n']
        services = c.execute('SELECT COUNT(DISTINCT service_name) n FROM recurring_issues').fetchone()['n']
        high = c.execute("SELECT COUNT(*) n FROM recurring_groups WHERE severity='High'").fetchone()['n']
        groups = c.execute('SELECT * FROM recurring_groups ORDER BY occurrences DESC,last_seen DESC LIMIT 100').fetchall()
        imports = c.execute('SELECT * FROM recurring_import_history ORDER BY id DESC LIMIT 10').fetchall()
        return total, patterns, services, high, groups, imports
    finally:
        c.close()


@recurring_bp.before_app_request
def _ensure_tables():
    if not getattr(current_app, '_recurring_db_ready', False):
        init_recurring_db()
        current_app._recurring_db_ready = True


@recurring_bp.get('/')
def dashboard():
    sync_existing_notes()
    total, patterns, services, high, groups, imports = _get_stats()
    return render_template('recurring/dashboard.html', total=total, patterns=patterns, services=services, high=high, groups=groups, imports=imports)


@recurring_bp.post('/run')
def run_now():
    try:
        result = run_detection(
            threshold=float(request.form.get('threshold', 0.32)),
            min_occurrences=int(request.form.get('min_occurrences', 2)),
            window_hours=int(request.form.get('window_hours', 87600))
        )
        flash(f"Deteksi selesai: {result['scanned']} issue dipindai, {result['groups']} pola ditemukan.", 'success')
    except Exception as exc:
        current_app.logger.exception('Recurring detection failed')
        flash(f'Proses deteksi gagal: {exc}', 'error')
    return redirect(url_for('recurring.dashboard'))


@recurring_bp.post('/import')
def import_excel():
    f = request.files.get('file')
    if not f or not f.filename:
        flash('Pilih file Excel terlebih dahulu.', 'error'); return redirect(url_for('recurring.dashboard'))
    filename = secure_filename(f.filename)
    if not filename.lower().endswith(('.xlsx', '.xls', '.csv')):
        flash('Format harus .xlsx, .xls, atau .csv.', 'error'); return redirect(url_for('recurring.dashboard'))
    try:
        df = pd.read_csv(f) if filename.lower().endswith('.csv') else pd.read_excel(f)
        df.columns = [str(x).strip().lower().replace(' ', '_') for x in df.columns]
        aliases = {
          'service_name':['service','service_name','servicename','nama_service','nama_service/fitur','feature','fitur','channel'],
          'error_message':['error','error_message','error_message/log','message','pesan_error','issue','deskripsi','description','kronologi'],
          'action_solved':['action_solved','action_solved ','action solved','resolution','solusi','tindakan penyelesaian'],
          'created_at':['created_at','date','tanggal','tanggal_issue','waktu','timestamp'],
          'ticket_id':['ticket_id','ticket','id','no_ticket','nomor_tiket'],
          'priority':['priority','prioritas','severity'], 'status':['status']
        }
        mapping = {}
        for target, opts in aliases.items():
            mapping[target] = next((x for x in opts if x in df.columns), None)
        if not mapping['error_message']:
            raise ValueError('Kolom error/description/issue tidak ditemukan. Gunakan header Error Message atau Description.')
        c = _conn(); inserted = 0; skipped = 0
        try:
            for ix, row in df.iterrows():
                get = lambda key, default='': row[mapping[key]] if mapping.get(key) and pd.notna(row[mapping[key]]) else default
                msg = str(get('error_message')).strip()
                if not msg: skipped += 1; continue
                sid = str(get('ticket_id', f'{filename}:{ix+2}'))
                if not sid or sid == '': sid = f'{filename}:{ix+2}'
                was_inserted = _insert_issue(c, 'excel', sid, sid, get('service_name','Unknown'), msg, msg, get('priority'), get('status'), get('created_at', _now()), get('action_solved'))
                inserted += int(was_inserted)
                skipped += int(not was_inserted)
            c.execute('INSERT INTO recurring_import_history(filename,imported_at,total_rows,inserted_rows,skipped_rows) VALUES(?,?,?,?,?)', (filename,_now(),len(df),inserted,skipped))
            c.commit()
        finally: c.close()
        flash(f'Import selesai: {inserted} baris baru dari {len(df)} baris.', 'success')
    except Exception as exc:
        current_app.logger.exception('Excel import failed')
        flash(f'Import gagal: {exc}', 'error')
    return redirect(url_for('recurring.dashboard'))


@recurring_bp.get('/group/<int:group_id>')
def group_detail(group_id):
    c = _conn()
    try:
        group = c.execute('SELECT * FROM recurring_groups WHERE id=?', (group_id,)).fetchone()
        if not group: return 'Pattern tidak ditemukan', 404
        issues = c.execute('''SELECT i.*,m.similarity FROM recurring_group_members m JOIN recurring_issues i ON i.id=m.issue_id WHERE m.group_id=? ORDER BY i.created_at DESC''', (group_id,)).fetchall()
        # Compare every pair on both reported problem and action taken.
        pairs = []
        for idx, left in enumerate(issues):
            for right in issues[idx + 1:]:
                li, ri = _issue_text(left), _issue_text(right)
                la, ra = _action_text(left), _action_text(right)
                issue_score = SequenceMatcher(None, li, ri).ratio() if li and ri else 0.0
                action_score_raw = SequenceMatcher(None, la, ra).ratio() if la and ra else 0.0
                shared_category = sorted(_issue_categories(left) & _issue_categories(right))
                shared_actions = sorted(_action_categories(left) & _action_categories(right))
                action_score = max(action_score_raw, 1.0 if shared_actions else 0.0)
                if shared_category:
                    reason = 'Kategori masalah sama: ' + ', '.join(shared_category)
                elif shared_actions:
                    reason = 'Tindakan tim mirip: ' + ', '.join(shared_actions)
                elif issue_score >= .30:
                    reason = 'Deskripsi masalah mirip'
                elif action_score_raw >= .25:
                    reason = 'Tindakan tim mirip (termasuk instruksi atau eskalasi)'
                else:
                    reason = 'Terhubung melalui tiket lain dalam kelompok'
                pairs.append({'left': left, 'right': right, 'score': max(issue_score, action_score),
                              'issue_score': issue_score, 'action_score': action_score, 'reason': reason,
                              'shared_actions': shared_actions,
                              'label': 'Mirip' if max(issue_score, action_score) >= .45 else 'Mirip sebagian'})
        return render_template('recurring/group.html', group=group, issues=issues, pairs=pairs)
    finally: c.close()


@recurring_bp.get('/export')
def export_excel():
    c = _conn()
    try:
        df = pd.read_sql_query('''SELECT g.pattern,g.detection_type,g.service_name,g.occurrences,g.first_seen,g.last_seen,g.severity,i.source,i.ticket_id,i.service_name AS issue_service,i.error_message,i.description,i.action_solved,i.status,i.created_at,m.similarity FROM recurring_groups g JOIN recurring_group_members m ON m.group_id=g.id JOIN recurring_issues i ON i.id=m.issue_id ORDER BY g.occurrences DESC''', c)
        from io import BytesIO
        out = BytesIO(); df.to_excel(out, index=False); out.seek(0)
        return send_file(out, as_attachment=True, download_name='recurring_issue_report.xlsx', mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    finally: c.close()


@recurring_bp.after_app_request
def _inject_recurring_shortcut(response):
    """Add a small shortcut to existing HTML pages without replacing old templates."""
    if (request.path.startswith('/recurring') or response.status_code != 200
            or 'text/html' not in (response.mimetype or '')):
        return response
    try:
        html = response.get_data(as_text=True)
        if 'id=\"recurringDetectorShortcut\"' in html or '</body>' not in html.lower():
            return response
        shortcut = '''<style>#recurringDetectorShortcut{position:fixed;left:20px;bottom:20px;z-index:8999;background:#172033;color:#fff;text-decoration:none;padding:11px 15px;border-radius:24px;font:600 12px Segoe UI,Arial;box-shadow:0 6px 20px #17203333}#recurringDetectorShortcut:hover{background:#2563eb}@media(max-width:600px){#recurringDetectorShortcut{left:12px;bottom:12px}}</style><a id=\"recurringDetectorShortcut\" href=\"/recurring/\">↻ Recurring Detector</a>'''
        html = re.sub(r'</body>', shortcut + '</body>', html, count=1, flags=re.I)
        response.set_data(html)
    except Exception:
        current_app.logger.exception('Could not inject recurring shortcut')
    return response
