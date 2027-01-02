from collections import deque
from datetime import datetime, timedelta, timezone
from html import escape
from io import BytesIO
from pathlib import Path
from threading import Event, Lock, Thread
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import Flask, jsonify, request, send_from_directory
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter


BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
STATIC_DIR = PROJECT_DIR / 'static'

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path='/static')
EXCEL_FILE = PROJECT_DIR / 'Lidlar.xlsx'
PENDING_LEADS_FILE = PROJECT_DIR / 'pending_leads.json'
TELEGRAM_OUTBOX_DIR = PROJECT_DIR / 'telegram_outbox'
SHEETS_OUTBOX_DIR = PROJECT_DIR / 'sheets_outbox'
HEADERS = ['Ism', 'Telefon', 'Kurs', 'Izoh', 'Yozilgan Sana']
LEAD_LOCK = Lock()
DELIVERY_LOCK = Lock()
DELIVERY_WAKE = Event()
RETRY_SECONDS = 60
TASHKENT = timezone(timedelta(hours=5))
TABLE_BUTTON = 'Jadval'
MAX_LENGTHS = {'name': 100, 'course': 100, 'note': 1000}
RATE_LIMIT, RATE_WINDOW = 10, 600
recent_requests = {}
delivery_thread = None


def load_environment():
    """Load local settings without an additional dependency."""
    for env_file in (PROJECT_DIR / '.env', BASE_DIR / '.env'):
        if not env_file.exists():
            continue

        for line in env_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if not os.getenv(key):
                os.environ[key] = value


load_environment()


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


def persist_lead(lead):
    """Keep every lead for the Excel export."""
    with LEAD_LOCK:
        pending_leads = load_pending_leads()
        save_pending_leads([*pending_leads, lead])
        return True


def queue_telegram_lead(lead):
    """Keep lead notifications queued if Telegram is temporarily unavailable."""
    TELEGRAM_OUTBOX_DIR.mkdir(exist_ok=True)
    message_id = f'{time.time_ns()}-{uuid.uuid4().hex}'
    temporary_file = TELEGRAM_OUTBOX_DIR / f'{message_id}.tmp'
    message_file = TELEGRAM_OUTBOX_DIR / f'{message_id}.json'
    temporary_file.write_text(json.dumps(lead, ensure_ascii=False), encoding='utf-8')
    temporary_file.replace(message_file)


def webhook_secret():
    """Use the configured secret, otherwise derive one from the bot token."""
    secret = os.getenv('TELEGRAM_WEBHOOK_SECRET')
    token = os.getenv('TELEGRAM_BOT_TOKEN')
    if secret or not token:
        return secret
    return hashlib.sha256(f'webhook:{token}'.encode('utf-8')).hexdigest()


def register_webhook():
    """Let Telegram call this site, so no paid background worker is needed."""
    base_url = os.getenv('APP_BASE_URL') or os.getenv('RENDER_EXTERNAL_URL')
    if not base_url or not os.getenv('TELEGRAM_BOT_TOKEN'):
        return True
    try:
        telegram_api_request('setWebhook', {
            'url': f'{base_url.rstrip("/")}/telegram/webhook',
            'secret_token': webhook_secret(),
            'allowed_updates': ['message'],
        })
    except (OSError, ValueError, RuntimeError):
        app.logger.exception('Telegram webhook could not be registered')
        return False
    return True


def telegram_api_request(method, payload, timeout=15):
    token = os.getenv('TELEGRAM_BOT_TOKEN')
    if not token:
        raise RuntimeError('Telegram bot token is missing.')

    telegram_request = Request(
        f'https://api.telegram.org/bot{token}/{method}',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    with urlopen(telegram_request, timeout=timeout) as response:
        result = json.loads(response.read().decode('utf-8'))
    if not result.get('ok'):
        raise RuntimeError(f'Telegram rejected {method}.')
    return result['result']


def send_telegram_message(chat_id, text, show_keyboard=False, parse_mode=None, link=None):
    payload = {'chat_id': chat_id, 'text': text}
    if parse_mode:
        payload['parse_mode'] = parse_mode
    if link:
        payload['reply_markup'] = {'inline_keyboard': [[{'text': "Jadvalni ochish", 'url': link}]]}
    elif show_keyboard:
        payload['reply_markup'] = {
            'keyboard': [[TABLE_BUTTON]],
            'resize_keyboard': True,
            'is_persistent': True,
        }
    telegram_api_request('sendMessage', payload)


def send_telegram_lead(lead):
    chat_id = os.getenv('TELEGRAM_ADMIN_CHAT_ID')
    if not chat_id:
        raise RuntimeError('Telegram admin chat ID is missing.')

    message = (
        '<b>Yangi royxatdan otish</b>\n\n'
        f'<b>Ism:</b> {escape(str(lead.get("name", "-")))}\n'
        f'<b>Telefon:</b> {escape(str(lead.get("phone", "-")))}\n'
        f'<b>Kurs:</b> {escape(str(lead.get("course", "-")))}\n'
        f'<b>Izoh:</b> {escape(str(lead.get("note") or "-"))}\n'
        f'<b>Vaqt:</b> {escape(str(lead.get("submitted_at", "-")))}'
    )
    send_telegram_message(chat_id, message, parse_mode='HTML')


def is_configuration_error(error):
    """A wrong chat ID is also a 400, but those leads must stay queued."""
    try:
        description = json.loads(error.read().decode('utf-8')).get('description', '')
    except (OSError, ValueError, AttributeError):
        return False
    return 'chat' in description.lower()


def process_telegram_outbox():
    if not TELEGRAM_OUTBOX_DIR.exists():
        return True

    for message_file in sorted(TELEGRAM_OUTBOX_DIR.glob('*.json')):
        try:
            lead = json.loads(message_file.read_text(encoding='utf-8'))
            if not isinstance(lead, dict):
                raise ValueError('Invalid lead notification.')
            send_telegram_lead(lead)
            message_file.unlink(missing_ok=True)
        except HTTPError as error:
            app.logger.exception('Telegram lead notification failed')
            if error.code != 400 or is_configuration_error(error):
                return False
            # Telegram never accepts this message: set it aside so it cannot block the others.
            message_file.replace(message_file.with_suffix('.rejected'))
        except (OSError, ValueError, KeyError, RuntimeError, URLError, TimeoutError):
            app.logger.exception('Telegram lead notification failed; it remains queued')
            return False
    return True


def queue_sheets_lead(lead):
    """Keep the lead on disk until Google Sheets confirms it."""
    if not os.getenv('SHEETS_WEBHOOK_URL'):
        return
    SHEETS_OUTBOX_DIR.mkdir(exist_ok=True)
    lead_id = uuid.uuid4().hex
    temporary_file = SHEETS_OUTBOX_DIR / f'{lead_id}.tmp'
    temporary_file.write_text(json.dumps({**lead, 'id': lead_id}, ensure_ascii=False), encoding='utf-8')
    temporary_file.replace(SHEETS_OUTBOX_DIR / f'{time.time_ns()}-{lead_id}.json')


def send_sheets_lead(lead):
    """Send one lead to the Apps Script web app. The script skips repeated ids."""
    sheets_request = Request(
        os.environ['SHEETS_WEBHOOK_URL'],
        data=json.dumps({**lead, 'secret': os.getenv('SHEETS_WEBHOOK_SECRET', '')}).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    with urlopen(sheets_request, timeout=10) as response:
        result = json.loads(response.read().decode('utf-8'))
    if not isinstance(result, dict) or not result.get('ok'):
        raise RuntimeError('Google Sheets rejected the lead.')


def process_sheets_outbox():
    if not os.getenv('SHEETS_WEBHOOK_URL') or not SHEETS_OUTBOX_DIR.exists():
        return
    for lead_file in sorted(SHEETS_OUTBOX_DIR.glob('*.json'), key=lambda path: path.name):
        try:
            send_sheets_lead(json.loads(lead_file.read_text(encoding='utf-8')))
            lead_file.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, RuntimeError):
            app.logger.exception('Google Sheets delivery failed; it remains queued')
            return


def deliver_outboxes():
    with DELIVERY_LOCK:
        process_telegram_outbox()
        process_sheets_outbox()


def delivery_loop():
    """Deliver queued leads in the background and retry every minute."""
    registered = False
    while True:
        DELIVERY_WAKE.clear()
        try:
            registered = registered or register_webhook()
            deliver_outboxes()
        except Exception:
            app.logger.exception('Lead delivery stopped; it will be retried')
        DELIVERY_WAKE.wait(RETRY_SECONDS)


@app.before_request
def start_delivery():
    global delivery_thread
    with LEAD_LOCK:
        if delivery_thread is None or not delivery_thread.is_alive():
            delivery_thread = Thread(target=delivery_loop, daemon=True)
            delivery_thread.start()


def is_rate_limited(address):
    now = time.monotonic()
    with LEAD_LOCK:
        for key in [key for key, times in recent_requests.items() if now - times[-1] > RATE_WINDOW]:
            del recent_requests[key]
        times = recent_requests.setdefault(address, deque())
        while times and now - times[0] > RATE_WINDOW:
            times.popleft()
        if len(times) >= RATE_LIMIT:
            return True
        times.append(now)
        return False


def create_excel_export():
    workbook = load_workbook(EXCEL_FILE) if EXCEL_FILE.exists() else Workbook()
    worksheet = workbook.active
    if worksheet.title == 'Sheet':
        worksheet.title = 'Lidlar'
    for index, header in enumerate(HEADERS, start=1):
        worksheet[f'{get_column_letter(index)}1'] = header
    worksheet.column_dimensions['E'].width = 22

    pending_leads = load_pending_leads()
    for lead in pending_leads:
        if not isinstance(lead, dict):
            raise ValueError('Invalid pending lead record.')
        worksheet.append([
            lead.get('name', ''),
            lead.get('phone', ''),
            lead.get('course', ''),
            lead.get('note', ''),
            lead.get('submitted_at', ''),
        ])

    file_contents = BytesIO()
    workbook.save(file_contents)
    return file_contents.getvalue()


def send_telegram_excel(chat_id):
    document = create_excel_export()
    token = os.getenv('TELEGRAM_BOT_TOKEN')
    if not token:
        raise RuntimeError('Telegram bot token is missing.')
    boundary = f'----LeadBot{uuid.uuid4().hex}'

    def field(name, value):
        return (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f'{value}\r\n'
        ).encode('utf-8')

    body = b''.join([
        field('chat_id', chat_id),
        field('caption', 'Royxatdan otgan oquvchilar'),
        (
            f'--{boundary}\r\n'
            'Content-Disposition: form-data; name="document"; filename="Lidlar.xlsx"\r\n'
            'Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n'
        ).encode('utf-8'),
        document,
        b'\r\n',
        f'--{boundary}--\r\n'.encode('utf-8'),
    ])
    telegram_request = Request(
        f'https://api.telegram.org/bot{token}/sendDocument',
        data=body,
        headers={'Content-Type': f'multipart/form-data; boundary={boundary}'},
        method='POST',
    )
    with urlopen(telegram_request, timeout=35) as response:
        result = json.loads(response.read().decode('utf-8'))
    if not result.get('ok'):
        raise RuntimeError('Telegram rejected the Excel file.')


def send_table(chat_id):
    """Send the Google Sheets link, or an Excel file until Sheets is connected."""
    table_url = os.getenv('SHEETS_VIEW_URL')
    if table_url:
        send_telegram_message(chat_id, "Barcha arizalar shu jadvalda:", link=table_url)
    else:
        send_telegram_excel(chat_id)


def handle_telegram_update(update):
    message = update.get('message')
    if not isinstance(message, dict):
        return
    chat = message.get('chat')
    if not isinstance(chat, dict):
        return
    chat_id = str(chat.get('id', ''))
    admin_chat_id = os.getenv('TELEGRAM_ADMIN_CHAT_ID')
    if not admin_chat_id:
        raise RuntimeError('Telegram admin chat ID is missing.')
    if chat_id != admin_chat_id:
        return

    text = (message.get('text') or '').strip()
    if text.startswith('/start'):
        send_telegram_message(
            chat_id,
            "Bot tayyor. Yangi arizalar shu yerga keladi. Hammasini ko'rish uchun Jadval tugmasini bosing.",
            show_keyboard=True,
        )
    elif text.casefold() in {'jadval', '/jadval', 'excel', '/excel'}:
        send_table(chat_id)


@app.route('/')
def index():
    return send_from_directory(STATIC_DIR, 'website1.html')


@app.route('/images/<filename>')
def serve_image(filename):
    return send_from_directory(STATIC_DIR / 'images', filename)


@app.route('/files/<filename>')
def serve_file_download(filename):
    return send_from_directory(STATIC_DIR / 'files', filename)


@app.route('/submit', methods=['POST'])
def submit_lead():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({'success': False, 'message': 'Malumotlar topilmadi.'}), 400

    name = str(data.get('name') or '').strip()
    phone = str(data.get('phone') or '').strip()
    course = str(data.get('course') or '').strip()
    note = str(data.get('note') or '').strip()
    if not name or not phone or not course:
        return jsonify({
            'success': False,
            'message': 'Iltimos, ism, telefon va kursni kiriting.',
        }), 400

    digits = re.sub(r'\D', '', phone)
    if not 9 <= len(digits) <= 15 or not re.fullmatch(r'[\d\s()+.\-]{9,30}', phone):
        return jsonify({
            'success': False,
            'message': "Telefon raqamini to'liq kiriting, masalan: +998 90 123 45 67.",
        }), 400
    if len(name) > MAX_LENGTHS['name'] or len(course) > MAX_LENGTHS['course'] or len(note) > MAX_LENGTHS['note']:
        return jsonify({'success': False, 'message': 'Matn juda uzun. Iltimos, qisqartiring.'}), 400

    address = request.headers.get('CF-Connecting-IP') or request.headers.get('X-Real-IP') or request.remote_addr
    if is_rate_limited(address):
        return jsonify({
            'success': False,
            'message': "Juda ko'p so'rov yuborildi. Birozdan keyin urinib ko'ring yoki telefon qiling.",
        }), 429

    lead = {
        'name': name,
        'phone': phone,
        'course': course,
        'note': note,
        'submitted_at': datetime.now(TASHKENT).strftime('%Y-%m-%d %H:%M:%S'),
    }

    try:
        persist_lead(lead)
        queue_telegram_lead(lead)
        queue_sheets_lead(lead)
    except (OSError, ValueError, KeyError):
        app.logger.exception('Lead could not be saved')
        return jsonify({
            'success': False,
            'message': 'Sorovni saqlashda xatolik yuz berdi. Qayta urinib koring.',
        }), 500

    DELIVERY_WAKE.set()
    return jsonify({'success': True, 'message': "So'rovingiz qabul qilindi. Tez orada bog'lanamiz!"})


@app.route('/telegram/webhook', methods=['POST'])
def telegram_webhook():
    secret = webhook_secret()
    if not secret:
        app.logger.error('Telegram webhook secret is not configured')
        return jsonify({'success': False}), 503

    provided_secret = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    if not hmac.compare_digest(provided_secret, secret):
        return jsonify({'success': False}), 401

    update = request.get_json(silent=True)
    if not isinstance(update, dict):
        return jsonify({'success': False}), 400

    DELIVERY_WAKE.set()
    try:
        handle_telegram_update(update)
    except (OSError, ValueError, KeyError, RuntimeError, HTTPError, URLError, TimeoutError):
        app.logger.exception('Telegram update could not be processed')
        return jsonify({'success': False}), 500
    return jsonify({'success': True})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
