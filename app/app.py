from datetime import datetime
from io import BytesIO
from pathlib import Path
from threading import Lock
import hmac
import json
import os
import re
import uuid

from flask import Flask, jsonify, request, send_file, send_from_directory
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter


BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
STATIC_DIR = PROJECT_DIR / 'static'

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path='/static')
EXCEL_FILE = PROJECT_DIR / 'Lidlar.xlsx'
PENDING_LEADS_FILE = PROJECT_DIR / 'pending_leads.json'
TELEGRAM_OUTBOX_DIR = PROJECT_DIR / 'telegram_outbox'
HEADERS = ['Ism', 'Telefon', 'Kurs', 'Izoh', 'Yozilgan Sana']
LEAD_LOCK = Lock()


def load_environment():
    """Load local settings without an additional dependency."""
    env_file = BASE_DIR / '.env'
    if not env_file.exists():
        return

    for line in env_file.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not os.getenv(key):
            os.environ[key] = value


def ensure_excel_file():
    if EXCEL_FILE.exists():
        return

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = 'Lidlar'
    for index, header in enumerate(HEADERS, start=1):
        worksheet[f'{get_column_letter(index)}1'] = header
    workbook.save(EXCEL_FILE)


def load_pending_leads():
    if not PENDING_LEADS_FILE.exists():
        return []
    try:
        leads = json.loads(PENDING_LEADS_FILE.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        app.logger.exception('Pending lead file could not be read')
        return []
    return leads if isinstance(leads, list) else []


def save_pending_leads(leads):
    temporary_file = PENDING_LEADS_FILE.with_suffix('.tmp')
    temporary_file.write_text(json.dumps(leads, ensure_ascii=False), encoding='utf-8')
    temporary_file.replace(PENDING_LEADS_FILE)


def save_leads_to_excel(leads):
    ensure_excel_file()
    workbook = load_workbook(EXCEL_FILE)
    worksheet = workbook.active
    for lead in leads:
        worksheet.append([
            lead['name'], lead['phone'], lead['course'], lead['note'], lead['submitted_at'],
        ])
    workbook.save(EXCEL_FILE)


def persist_lead(lead):
    """Save to Excel, or keep it in a local queue while Office has the file open."""
    with LEAD_LOCK:
        pending_leads = load_pending_leads()
        try:
            save_leads_to_excel([*pending_leads, lead])
        except PermissionError:
            save_pending_leads([*pending_leads, lead])
            return False

        if PENDING_LEADS_FILE.exists():
            PENDING_LEADS_FILE.unlink()
        return True


def queue_telegram_lead(lead):
    """The bot sends outbox records, so the web server does not need Telegram access."""
    TELEGRAM_OUTBOX_DIR.mkdir(exist_ok=True)
    message_id = uuid.uuid4().hex
    temporary_file = TELEGRAM_OUTBOX_DIR / f'{message_id}.tmp'
    message_file = TELEGRAM_OUTBOX_DIR / f'{message_id}.json'
    temporary_file.write_text(json.dumps(lead, ensure_ascii=False), encoding='utf-8')
    temporary_file.replace(message_file)


def authorize_internal_request():
    token = os.getenv('INTERNAL_API_TOKEN')
    if not token:
        return jsonify({'success': False, 'message': 'Outbox API is not configured.'}), 503

    expected = f'Bearer {token}'
    provided = request.headers.get('Authorization', '')
    if not hmac.compare_digest(provided, expected):
        return jsonify({'success': False, 'message': 'Unauthorized.'}), 401
    return None


@app.route('/')
def index():
    return send_from_directory(STATIC_DIR, 'website1.html')


@app.route('/images/<filename>')
def serve_image(filename):
    return send_from_directory(STATIC_DIR / 'images', filename)


@app.route('/files/<filename>')
def serve_file_download(filename):
    return send_from_directory(STATIC_DIR / 'files', filename)


@app.route('/internal/telegram-outbox', methods=['GET'])
def get_telegram_outbox():
    authorization_error = authorize_internal_request()
    if authorization_error:
        return authorization_error

    if not TELEGRAM_OUTBOX_DIR.exists():
        return jsonify([])

    records = []
    for message_file in sorted(TELEGRAM_OUTBOX_DIR.glob('*.json')):
        try:
            lead = json.loads(message_file.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            app.logger.exception('Telegram outbox record could not be read')
            return jsonify({'success': False, 'message': 'Outbox record could not be read.'}), 500
        if not isinstance(lead, dict):
            app.logger.error('Invalid Telegram outbox record: %s', message_file.name)
            return jsonify({'success': False, 'message': 'Invalid outbox record.'}), 500
        records.append({'id': message_file.stem, 'lead': lead})
    return jsonify(records)


@app.route('/internal/telegram-outbox/<message_id>', methods=['DELETE'])
def delete_telegram_outbox_record(message_id):
    authorization_error = authorize_internal_request()
    if authorization_error:
        return authorization_error
    if not re.fullmatch(r'[0-9a-f]{32}', message_id):
        return jsonify({'success': False, 'message': 'Outbox record not found.'}), 404

    message_file = TELEGRAM_OUTBOX_DIR / f'{message_id}.json'
    try:
        message_file.unlink()
    except FileNotFoundError:
        return jsonify({'success': False, 'message': 'Outbox record not found.'}), 404
    except OSError:
        app.logger.exception('Telegram outbox record could not be deleted')
        return jsonify({'success': False, 'message': 'Outbox record could not be deleted.'}), 500
    return jsonify({'success': True})


@app.route('/internal/excel', methods=['GET'])
def download_internal_excel():
    authorization_error = authorize_internal_request()
    if authorization_error:
        return authorization_error
    if not EXCEL_FILE.exists():
        return jsonify({'success': False, 'message': 'Lead workbook not found.'}), 404

    try:
        workbook = load_workbook(EXCEL_FILE)
        for lead in load_pending_leads():
            workbook.active.append([
                lead.get('name', ''),
                lead.get('phone', ''),
                lead.get('course', ''),
                lead.get('note', ''),
                lead.get('submitted_at', ''),
            ])
        file_contents = BytesIO()
        workbook.save(file_contents)
        file_contents.seek(0)
    except (OSError, ValueError, KeyError):
        app.logger.exception('Lead workbook export failed')
        return jsonify({'success': False, 'message': 'Lead workbook export failed.'}), 500

    return send_file(
        file_contents,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='Lidlar.xlsx',
    )


@app.route('/submit', methods=['POST'])
def submit_lead():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({'success': False, 'message': 'Malumotlar topilmadi.'}), 400

    name = data.get('name', '').strip()
    phone = data.get('phone', '').strip()
    course = data.get('course', '').strip()
    note = data.get('note', '').strip()
    if not name or not phone or not course:
        return jsonify({
            'success': False,
            'message': 'Iltimos, ism, telefon va kursni kiriting.',
        }), 400

    lead = {
        'name': name,
        'phone': phone,
        'course': course,
        'note': note,
        'submitted_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }

    try:
        excel_saved = persist_lead(lead)
        queue_telegram_lead(lead)
    except (OSError, ValueError, KeyError):
        app.logger.exception('Lead could not be saved')
        return jsonify({
            'success': False,
            'message': 'Sorovni saqlashda xatolik yuz berdi. Qayta urinib koring.',
        }), 500

    if excel_saved:
        message = 'Sorov qabul qilindi. Admin botiga yuboriladi.'
    else:
        message = 'Sorov qabul qilindi. Excel fayli ochiq, shuning uchun royxatga keyin qoshiladi.'
    return jsonify({'success': True, 'message': message})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
