import json
import os
from pathlib import Path
import re
from urllib.request import Request, urlopen


PROJECT_DIR = Path(__file__).resolve().parent.parent


def load_setting(name):
    value = os.getenv(name)
    if value:
        return value

    env_file = PROJECT_DIR / '.env'
    if not env_file.exists():
        return None

    for line in env_file.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        if key.strip() == name:
            return value.strip().strip('"').strip("'")
    return None


def set_webhook():
    token = load_setting('TELEGRAM_BOT_TOKEN')
    base_url = load_setting('APP_BASE_URL')
    secret = load_setting('TELEGRAM_WEBHOOK_SECRET')
    if not token or not base_url or not secret:
        raise RuntimeError('TELEGRAM_BOT_TOKEN, APP_BASE_URL, and TELEGRAM_WEBHOOK_SECRET are required.')
    if not base_url.startswith('https://'):
        raise RuntimeError('APP_BASE_URL must use HTTPS.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', secret):
        raise RuntimeError('TELEGRAM_WEBHOOK_SECRET contains unsupported characters.')

    payload = {
        'url': f'{base_url.rstrip("/")}/telegram/webhook',
        'secret_token': secret,
        'allowed_updates': ['message'],
    }
    request = Request(
        f'https://api.telegram.org/bot{token}/setWebhook',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    with urlopen(request, timeout=20) as response:
        result = json.loads(response.read().decode('utf-8'))
    if not result.get('ok'):
        raise RuntimeError(f'Telegram rejected setWebhook: {result.get("description", "unknown error")}')

    print(f'Webhook configured: {payload["url"]}')


if __name__ == '__main__':
    set_webhook()
