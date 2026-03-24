import os
import re
import logging
import pdfplumber
import pandas as pd

import config

logger = logging.getLogger(__name__)

PCT_RE = re.compile(r'^-?\d+%$')           # "52%" or "-14%"
Q_RE   = re.compile(r"^Q[1-4]('?\d{2})?$") # "Q1", "Q1'26", "Q4'25" …


# ── low-level helpers ─────────────────────────────────────────────────────────

def _pct_words(page):
    """(x0, top, int_value) for every %-token on a page."""
    return [
        (round(w['x0'], 1), round(w['top'], 1), int(w['text'].replace('%', '')))
        for w in page.extract_words()
        if PCT_RE.match(w['text'])
    ]


def _find_section_page(pdf, title_keywords: list[str], exclude: list[str] = None) -> int | None:
    """
    Return 0-based page index whose extracted text contains ALL title_keywords
    and NONE of the exclude keywords (case-insensitive).
    Returns the first matching page.
    """
    for i, page in enumerate(pdf.pages):
        text = (page.extract_text() or '').lower()
        if all(kw.lower() in text for kw in title_keywords):
            if exclude and any(ex.lower() in text for ex in exclude):
                continue
            return i
    return None


def _rightmost_q_x(words) -> float | None:
    """
    Find x-center of the rightmost Q# label in a list of word dicts.
    These axis labels mark the latest quarter bar.
    Strategy: find the y-level with the most Q# labels (= the axis row),
    then return the centre-x of the rightmost one.
    """
    q_words = [w for w in words if Q_RE.match(w['text'])]
    if not q_words:
        return None

    # Group by y (bucket to nearest 3px)
    y_groups: dict[int, list] = {}
    for w in q_words:
        key = round(w['top'] / 3) * 3
        y_groups.setdefault(key, []).append(w)

    # Pick the row with the most Q labels (= the chart axis)
    axis_row = max(y_groups.values(), key=len)
    rightmost = max(axis_row, key=lambda w: w['x0'])
    return rightmost['x0']   # use left-edge: aligns with bar-label x0


def _life_stage_band_q_x(words) -> list[tuple[str, float]]:
    """
    For page 6 (By Life Stage) find the x0 of the latest-quarter bar for each
    of the 4 life-stage segments.

    Strategy: find all Q# axis labels, sort by x0, split evenly into 4 groups
    (one per segment left-to-right), and return the x0 of the rightmost label
    in each group.  This avoids relying on header-word positions which can
    shift between PDF versions.
    Segment order is always: Young Investors, Mid-Life, Mature, Retired (L→R).
    """
    SEGMENTS = ['YOUNGINVESTORS', 'MIDLIFE', 'MATURE', 'RETIRED']
    N_SEGMENTS = len(SEGMENTS)

    q_words = sorted(
        [w for w in words if Q_RE.match(w['text'])],
        key=lambda w: w['x0']
    )
    if len(q_words) < N_SEGMENTS:
        return []

    # Split evenly — works for any number of quarters per segment
    n     = len(q_words)
    chunk = n // N_SEGMENTS
    result: list[tuple[str, float]] = []
    for i, seg in enumerate(SEGMENTS):
        group    = q_words[i * chunk : (i + 1) * chunk]
        rightmost = max(group, key=lambda w: w['x0'])
        result.append((seg, rightmost['x0']))   # x0 aligns with bar labels
    return result


# ── page-level extractors ─────────────────────────────────────────────────────

def _extract_trend_chart(page, field_order: list[str]) -> dict:
    """
    Generic extractor for a single-segment trend chart (pages 5, 8).
    Finds the latest-quarter x-position from axis Q# labels, then collects
    all % values within ±TOLERANCE of that x, sorted top-to-bottom.
    """
    TOLERANCE = 16   # px: bars are narrow — ±16 captures the bar without neighbours

    words = page.extract_words()
    latest_x = _rightmost_q_x(words)
    if latest_x is None:
        logger.warning("Could not detect latest-quarter x-position")
        return {}

    logger.debug(f"Latest quarter bar x-centre: {latest_x:.1f}")
    vals = sorted(
        [(top, val) for x0, top, val in _pct_words(page)
         if abs(x0 - latest_x) < TOLERANCE],
        key=lambda r: r[0]
    )

    result = {}
    for i, field in enumerate(field_order):
        if field and i < len(vals):
            result[field] = vals[i][1]
    logger.info(f"Trend chart: {len(result)} values (latest_x={latest_x:.1f})")
    return result


def _page5_total(pdf, page_idx: int) -> dict:
    field_order = [
        'STCSR.OUTLOOKUSSTOCKMARKET.TOTAL.BULLISHNET.Q',
        'STCSR.OUTLOOKUSSTOCKMARKET.TOTAL.MARKETPERFORMWELLPOSITIONED.Q',
        'STCSR.OUTLOOKUSSTOCKMARKET.TOTAL.MARKETPERFORMINCREASEALLOCATION.Q',
        'STCSR.OUTLOOKUSSTOCKMARKET.TOTAL.CORRECTIONCONCERNEDABOUTIMPACT.Q',
        'STCSR.OUTLOOKUSSTOCKMARKET.TOTAL.CORRECTIONCONFIDENTINPLAN.Q',
        'STCSR.OUTLOOKUSSTOCKMARKET.TOTAL.BEARISHNET.Q',
        'STCSR.OUTLOOKUSSTOCKMARKET.TOTAL.DONTKNOW.Q',
    ]
    result = _extract_trend_chart(pdf.pages[page_idx], field_order)
    logger.info(f"Page {page_idx+1} (Total): {len(result)} values")
    return result


def _page6_life_stage(pdf, page_idx: int) -> dict:
    """
    Page 6 — By Life Stage.
    For each of the 4 segments, find the Q1'26 bar x, then collect the 7
    % values nearest to that x (sorted by y = top-to-bottom field order).
    """
    TOLERANCE = 15
    METRIC_SUFFIX = [
        'BULLISHNET',
        'MARKETPERFORMWELLPOSITIONED',
        'MARKETPERFORMINCREASEALLOCATION',
        'CORRECTIONCONCERNEDABOUTIMPACT',
        'CORRECTIONCONFIDENTINPLAN',
        'BEARISHNET',
        'DONTKNOW',
    ]

    page  = pdf.pages[page_idx]
    words = page.extract_words()
    pw    = _pct_words(page)

    seg_q_xs = _life_stage_band_q_x(words)
    if not seg_q_xs:
        logger.warning("Page 6: could not detect life stage segments")
        return {}

    result = {}
    for segment, q1_x in seg_q_xs:
        vals = sorted(
            [(top, val) for x0, top, val in pw if abs(x0 - q1_x) < TOLERANCE],
            key=lambda r: r[0]
        )
        for i, suffix in enumerate(METRIC_SUFFIX):
            if i < len(vals):
                field = f'STCSR.OUTLOOKUSSTOCKMARKETLIFESTAGE.{segment}.{suffix}.Q'
                result[field] = vals[i][1]

    logger.info(f"Page {page_idx+1} (Life Stage): {len(result)} values")
    return result


def _page7_sectors(pdf, page_idx: int) -> dict:  # noqa: C901
    """
    Page 7 — Sector Sentiment (Q4'25 vs Q1'26 pairs).
    Completely context-driven:
      - Sector labels detected from header words (y near chart top)
      - Q1'26 bar positions detected from "Q1'26" text labels at chart bottom
      - Values matched by proximity to those detected x-positions
    """
    SECTOR_NAME_MAP = {
        'information': 'INFORMATIONTECHNOLOGY',
        'energy':      'ENERGY',
        'utilities':   'UTILITIES',
        'finance':     'FINANCE',
        'materials':   'MATERIALS',
        'industrials': 'INDUSTRIALS',
        'health':      'HEALTHCARE',
        'communi':     'COMMUNICATIONS',   # matches "Communi-" and "communications"
        'staples':     'CONSUMERSTAPLES',
        'real':        'REALESTATE',
        'discretionary': 'CONSUMERDISCRETIONARY',
    }
    TOLERANCE = 22

    page  = pdf.pages[page_idx]
    words = page.extract_words()
    pw    = _pct_words(page)

    # ── 1. Q1'26 label x-positions (already "Q1'26" text) ────────────────────
    q1_labels = [w for w in words if w['text'] == "Q1'26"]
    if not q1_labels:
        logger.warning("Page 7: no Q1'26 labels found")
        return {}
    q1_xs = sorted(w['x0'] for w in q1_labels)   # one x per sector

    # ── 2. Sector header words — find the chart header row ───────────────────
    # The sector label row sits directly above the bars (y ≈ 160-190).
    # The page title also contains sector keywords (e.g. "Energy,") at y ≈ 20;
    # we exclude anything above the chart mid-point (y < half-page height).
    page_mid_y = pdf.pages[page_idx].height / 2
    header_ys = [
        w['top'] for w in words
        if w['text'].lower().rstrip('-,') in SECTOR_NAME_MAP
        and w['top'] > page_mid_y * 0.3   # must be below ~30% of page height
    ]
    if not header_ys:
        logger.warning("Page 7: no sector header words found")
        return {}
    y_lo = min(header_ys) - 5
    y_hi = max(header_ys) + 20

    hdr_words = sorted(
        [w for w in words if y_lo <= w['top'] <= y_hi],
        key=lambda w: w['x0']
    )

    # ── 3. Build (sector_x, field_suffix) by scanning header words L→R ───────
    sector_anchors: list[tuple[float, str]] = []
    i = 0
    while i < len(hdr_words):
        tok  = hdr_words[i]['text'].lower().rstrip('-,')
        x0   = hdr_words[i]['x0']

        # Multi-word cases: look one word ahead if it's close
        def _next_tok():
            if i + 1 < len(hdr_words) and hdr_words[i+1]['x0'] - x0 < 70:
                return hdr_words[i+1]['text'].lower()
            return ''

        if tok == 'consumer':
            nxt = _next_tok()
            if 'staples' in nxt:
                sector_anchors.append((x0, 'CONSUMERSTAPLES'))
                i += 2; continue
            elif 'discret' in nxt:
                sector_anchors.append((x0, 'CONSUMERDISCRETIONARY'))
                i += 2; continue
            i += 1; continue

        if tok in ('health', 'real', 'information', 'communi'):
            nxt = _next_tok()
            if nxt:
                field = {
                    'health':       'HEALTHCARE',
                    'real':         'REALESTATE',
                    'information':  'INFORMATIONTECHNOLOGY',
                    'communi':      'COMMUNICATIONS',
                }.get(tok)
                if field:
                    sector_anchors.append((x0, field))
                    i += 2; continue

        field = SECTOR_NAME_MAP.get(tok)
        if field and not any(f == field for _, f in sector_anchors):
            sector_anchors.append((x0, field))
        i += 1

    # ── 4. For each sector, match to nearest Q1'26 x, extract values ─────────
    result = {}
    for sec_x, field_suffix in sector_anchors:
        q1_bar_x = min(q1_xs, key=lambda qx: abs(qx - sec_x))

        bullish = [v for x0, _, v in pw if abs(x0 - q1_bar_x) < TOLERANCE and v > 0]
        bearish = [v for x0, _, v in pw if abs(x0 - q1_bar_x) < TOLERANCE and v < 0]

        if bullish:
            result[f'STCSR.SECTORSENTIMENTNEXTTHREEMONTHS.BULLISH.{field_suffix}.Q'] = bullish[0]
        if bearish:
            result[f'STCSR.SECTORSENTIMENTNEXTTHREEMONTHS.BEARISH.{field_suffix}.Q'] = bearish[0]

    logger.info(f"Page {page_idx+1} (Sectors): {len(result)} values for {len(sector_anchors)} sectors")
    return result


def _page8_confidence(pdf, page_idx: int) -> dict:
    """
    Page 8 — Trader Confidence Trends.
    Three series; only 'Confident In Decision Making' and 'Good Time to Invest'
    are in map.json. Detect their series by finding the y-ranges of their
    legend labels, then use the rightmost Q# label for the latest-quarter bar.
    """
    # The three legend labels appear at the bottom of the chart
    SERIES_FIELD = {
        'confident': 'STCSR.CONFIDENCEINVESTMENTDECISIONMAKING.PERCENTVERYCONFIDENT.Q',
        'invest':    'STCSR.ISTHISGOODORBADTIMETOINVEST.PERCENTVERYGOOD.Q',
        # "better off" is NOT in map.json — skip
    }

    page  = pdf.pages[page_idx]
    words = page.extract_words()
    pw    = _pct_words(page)

    latest_x = _rightmost_q_x(words)
    if latest_x is None:
        logger.warning("Page 8: could not detect latest-quarter x")
        return {}

    TOLERANCE = 16
    q1_vals = sorted(
        [(top, val) for x0, top, val in pw
         if abs(x0 - latest_x) < TOLERANCE and val > 0],
        key=lambda r: r[0]
    )

    # Match each legend label text to its y-centre, then find the nearest series value
    legend_labels: list[tuple[str, float]] = []   # (keyword, y_centre)
    for w in words:
        tok = w['text'].lower()
        for kw in SERIES_FIELD:
            if kw in tok:
                legend_labels.append((kw, (w['top'] + w.get('bottom', w['top'])) / 2))
                break

    # Positional order is stable: Confident (topmost) → skip BetterOff → Good Time (bottommost)
    result = {}
    if len(q1_vals) >= 1:
        result['STCSR.CONFIDENCEINVESTMENTDECISIONMAKING.PERCENTVERYCONFIDENT.Q'] = q1_vals[0][1]
    if len(q1_vals) >= 3:
        result['STCSR.ISTHISGOODORBADTIMETOINVEST.PERCENTVERYGOOD.Q'] = q1_vals[2][1]

    logger.info(f"Page {page_idx+1} (Confidence): {len(result)} values")
    return result


def _page14_sentiment(pdf, page_idx: int) -> dict:
    """
    Page 14 — Sentiment Over Next 3 Months.
    Clean table: each line is  'Label  Bullish%  Bearish%  DontKnow%'
    Label matching is fuzzy (lowercase, partial contains).
    """
    LABEL_MAP = {
        'growth stocks':                  'GROWTHSTOCKS',
        'artificial intelligence stocks': 'ARTIFICIALINTELLIGENCE',
        'value stocks':                   'VALUESTOCKS',
        'domestic stocks':                'DOMESTICSTOCKS',
        'equities in general':            'EQUITIESINGENERAL',
        'mega cap tech stocks':           'MEGACAPTECHSTOCKS',
        'international stocks':           'INTERNATIONALSTOCKS',
        'fixed income':                   'FIXEDINCOME',
        'cryptocurrencies':               'CRYPTOCURRENCIES',
    }
    ROW_RE = re.compile(r'^(.+?)\s+(\d+)%\s+(\d+)%\s+(\d+)%$')
    text = pdf.pages[page_idx].extract_text() or ''

    result = {}
    for line in text.splitlines():
        m = ROW_RE.match(line.strip())
        if not m:
            continue
        label  = m.group(1).strip().lower()
        b, br, dk = int(m.group(2)), int(m.group(3)), int(m.group(4))
        for key, suffix in LABEL_MAP.items():
            if key in label or label in key:
                result[f'STCSR.SENTIMENTNEXTTHREEMONTHS.BULLISH.{suffix}.Q']  = b
                result[f'STCSR.SENTIMENTNEXTTHREEMONTHS.BEARISH.{suffix}.Q']  = br
                result[f'STCSR.SENTIMENTNEXTTHREEMONTHS.DONTKNOW.{suffix}.Q'] = dk
                break

    logger.info(f"Page {page_idx+1} (Sentiment): {len(result)} values")
    return result


def _page4_actions(pdf, page_idx: int) -> dict:
    """
    Page 4 — Snapshot.
    Actions listed as 'Label  XX%' (sometimes across two lines).
    Keyword matching: any line containing the keyword gets its % value.
    """
    KEYWORD_MAP = {
        'individual stocks':        'MOVEINTOINDIVIDUALSTOCKS',
        'add money':                'ADDMONEYTOINVPORTFOLIO',
        'into etfs':                'MOVEINTOETFS',
        'another type':             'MOVEINTOANTOTHERTYPEINVESTMENTVEHICLE',
        'cash investments':         'MOVEINTOCASHINVESTMENTS',
        'guidance or advice':       'SEEKINVESTINGGUIDANCEORADVICE',
        'into fixed income':         'MOVEINTOFIXEDINCOMEINVESTMENTS',
        'take money out':           'TAKEMONEYOFINVPORTFOLIO',
        'mutual funds':             'MOVEINTOMUTUALFUNDS',
    }
    VAL_RE = re.compile(r'(\d+)%')
    text  = pdf.pages[page_idx].extract_text() or ''
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    # Merge a bare "XX%" line onto the previous line (label split across lines)
    merged: list[str] = []
    for line in lines:
        if VAL_RE.fullmatch(line) and merged:
            merged[-1] += ' ' + line
        else:
            merged.append(line)

    result = {}
    for idx, line in enumerate(merged):
        low = line.lower()
        for kw, suffix in KEYWORD_MAP.items():
            if kw in low:
                # Try % on this line first; if absent, scan next 3 lines
                m = VAL_RE.search(line)
                if not m:
                    for j in range(1, 4):
                        if idx + j < len(merged):
                            m = VAL_RE.search(merged[idx + j])
                            if m:
                                break
                if m:
                    field = f'STCSR.ACTIONSTAKENANDPLANNEDNEXTTHREEMONTHS.NEXT3MONTHS.{suffix}.Q'
                    result[field] = int(m.group(1))
                break

    # "Other" — standalone line
    for line in merged:
        if line.strip().lower().startswith('other'):
            m = VAL_RE.search(line)
            if m:
                result['STCSR.ACTIONSTAKENANDPLANNEDNEXTTHREEMONTHS.NEXT3MONTHS.OTHER.Q'] = int(m.group(1))
                break

    logger.info(f"Page {page_idx+1} (Actions): {len(result)} values")
    return result


def _quarter_label(pdf) -> str:
    """Derive 'YYYY-QN' from page 1 title text."""
    text = (pdf.pages[0].extract_text() or '')
    m = re.search(r'Q([1-4])\s+(\d{4})', text, re.IGNORECASE)
    return f"{m.group(2)}-Q{m.group(1)}" if m else ''


# ── public API ────────────────────────────────────────────────────────────────

def extract(pdf_path: str) -> pd.DataFrame:
    """
    Open the PDF, auto-detect each section's page, extract Q1'26 values,
    and return a single-row DataFrame aligned to config.HEADER_ROW1.
    """
    logger.info(f"Extracting: {pdf_path}")

    with pdfplumber.open(pdf_path) as pdf:
        quarter = _quarter_label(pdf)
        logger.info(f"Quarter: {quarter}")

        # ── Detect section pages by title keywords ────────────────────────────
        pages = {
            'snapshot':   _find_section_page(pdf, ['Trader Sentiment Snapshot']),
            'total':      _find_section_page(pdf, ['Outlook For U.S. Stock Market'],
                                              exclude=['By Life Stage']),
            'life_stage': _find_section_page(pdf, ['Outlook For U.S. Stock Market By Life Stage']),
            'sectors':    _find_section_page(pdf, ['Sector Sentiment']),
            'confidence': _find_section_page(pdf, ['Trader Confidence Trends']),
            'sentiment':  _find_section_page(pdf, ['Sentiment Over Next 3 Months'],
                                              exclude=['Five Most Bullish', 'Five Most']),
        }
        for k, v in pages.items():
            if v is None:
                logger.warning(f"Could not find page for section: {k}")
            else:
                logger.info(f"Section '{k}' -> page {v+1}")

        # ── Extract each section ──────────────────────────────────────────────
        data: dict = {}

        if pages['total'] is not None:
            data.update(_page5_total(pdf, pages['total']))

        if pages['life_stage'] is not None:
            data.update(_page6_life_stage(pdf, pages['life_stage']))

        if pages['sectors'] is not None:
            data.update(_page7_sectors(pdf, pages['sectors']))

        if pages['confidence'] is not None:
            data.update(_page8_confidence(pdf, pages['confidence']))

        if pages['sentiment'] is not None:
            data.update(_page14_sentiment(pdf, pages['sentiment']))

        if pages['snapshot'] is not None:
            data.update(_page4_actions(pdf, pages['snapshot']))

    # ── Build output row aligned to HEADER_ROW1 ──────────────────────────────
    row = {'Quarter': quarter}
    for field_id in config.FIELD_MAP:
        row[field_id] = data.get(field_id, None)

    missing = [k for k, v in row.items() if v is None and k != 'Quarter']
    if missing:
        logger.warning(f"{len(missing)} fields missing: {missing}")

    populated = sum(1 for k, v in row.items() if v is not None and k != 'Quarter')
    logger.info(f"Extraction complete: {populated}/{len(config.FIELD_MAP)} fields populated")

    return pd.DataFrame([row], columns=config.HEADER_ROW1)


def write_excel(df: pd.DataFrame) -> str:
    """
    Write DataFrame to output Excel with two header rows:
      Row 1 — field IDs    (config.HEADER_ROW1)
      Row 2 — human labels (config.HEADER_ROW2)
    Data rows start at row 3.
    Appends to existing file if present; deduplicates by Quarter.
    """
    import openpyxl
    os.makedirs(config.OUTPUT_DIR, exist_ok=True)
    out_path = os.path.join(config.OUTPUT_DIR, config.OUTPUT_FILENAME)

    if os.path.exists(out_path):
        existing = pd.read_excel(out_path, header=None, skiprows=2)
        existing.columns = config.HEADER_ROW1
        combined = (
            pd.concat([existing, df], ignore_index=True)
            .drop_duplicates(subset='Quarter', keep='last')
            .sort_values('Quarter')
            .reset_index(drop=True)
        )
    else:
        combined = df

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(config.HEADER_ROW1)
    ws.append(config.HEADER_ROW2)
    for _, row in combined.iterrows():
        ws.append([row[col] for col in config.HEADER_ROW1])

    wb.save(out_path)
    logger.info(f"Output -> {out_path} ({len(combined)} data rows)")
    return out_path


# ── standalone test ───────────────────────────────────────────────────────────
if __name__ == '__main__':
    import sys, glob
    sys.stdout.reconfigure(encoding='utf-8')

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[logging.StreamHandler(sys.stdout)]
    )

    pdfs = sorted(glob.glob(os.path.join(config.DOWNLOAD_DIR, '*.pdf')))
    if not pdfs:
        print("No PDFs in downloads/")
        sys.exit(1)

    df = extract(pdfs[-1])
    row = df.iloc[0]

    print(f"\nQuarter : {row['Quarter']}")
    print(f"\n{'Field ID':<72}  Value")
    print('-' * 82)
    for col in config.HEADER_ROW1:
        if col != 'Quarter' and row[col] is not None:
            print(f"{col:<72}  {row[col]}")

    populated = sum(1 for c in config.FIELD_MAP if row[c] is not None)
    print(f"\nPopulated: {populated} / {len(config.FIELD_MAP)}")
