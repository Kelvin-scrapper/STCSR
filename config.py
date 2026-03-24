import os
import json

# ── Paths ─────────────────────────────────────────────────────────────────────
BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, 'downloads')
OUTPUT_DIR   = os.path.join(BASE_DIR, 'output')

# ── Source ────────────────────────────────────────────────────────────────────
BASE_URL = 'https://www.aboutschwab.com/research'

# ── Browser ───────────────────────────────────────────────────────────────────
HEADLESS_MODE = True   # always True — Docker has no display
WAIT_TIMEOUT  = 60

# ── Output ────────────────────────────────────────────────────────────────────
OUTPUT_FILENAME = 'STCSR_DATA_.xlsx'   # no timestamps

# ── Target report identifiers ─────────────────────────────────────────────────
# Used to locate the correct report card on the research page
REPORT_KEYWORD      = 'Trader Client'          # must appear in the link text
REPORT_QUARTER_RE   = r'Q([1-4])\s+(\d{4})'   # captures quarter number and year
VIEW_LINK_TEXT      = 'View Schwab'            # partial text on the "View report" anchor
REPORT_SECTION_CSS  = '.col-lg-6'             # CSS selector for report cards grid

# ── Column map: field IDs -> human labels ─────────────────────────────────────
# Source of truth for both header rows and column ordering in the output Excel.
# map.json is generated once from the reference CSV and checked into source control.
_MAP_PATH = os.path.join(BASE_DIR, 'map.json')
with open(_MAP_PATH, encoding='utf-8') as _f:
    FIELD_MAP: dict[str, str] = json.load(_f)   # OrderedDict — insertion order preserved

# Row 1 of the output Excel: machine-readable field IDs
HEADER_ROW1: list[str] = ['Quarter'] + list(FIELD_MAP.keys())

# Row 2 of the output Excel: human-readable labels
HEADER_ROW2: list[str] = ['Quarter'] + list(FIELD_MAP.values())
