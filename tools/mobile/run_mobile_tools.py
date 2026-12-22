from pathlib import Path
import subprocess
import sys


SCRIPT_DIR = Path(__file__).resolve().parent
ORDER = (
    'fix_html.py',
    'make_adjustments.py',
    'make_grid.py',
    'add_aos.py',
    'fix_aos.py',
    'remove_backslashes.py',
)


if __name__ == '__main__':
    for script_name in ORDER:
        script = SCRIPT_DIR / script_name
        print(f'Running {script_name}')
        subprocess.run([sys.executable, str(script)], check=True)
