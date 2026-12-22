from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
HTML_FILE = PROJECT_ROOT / 'static' / 'website1.html'

with HTML_FILE.open('r', encoding='utf-8') as f:
    html = f.read()

# Remove the literal backslashes that were injected before the class closing quotes
html = html.replace('\\" data-aos=', '" data-aos=')

with HTML_FILE.open('w', encoding='utf-8') as f:
    f.write(html)
