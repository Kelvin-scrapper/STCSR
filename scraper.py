import os
import re
import sys
import time
import logging
from datetime import datetime

import requests

import config

logger = logging.getLogger(__name__)

# ── Logging: file + console ───────────────────────────────────────────────────
os.makedirs(os.path.join(config.BASE_DIR, 'logs'), exist_ok=True)
_ts = datetime.now().strftime('%Y%m%d_%H%M%S')
_log_file = os.path.join(config.BASE_DIR, 'logs', f'{_ts}.log')

# Only add handlers if root logger has none yet (avoids duplicate lines)
_root = logging.getLogger()
if not _root.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(_log_file),
            logging.StreamHandler(sys.stdout),
        ]
    )


# ── Assertion helpers ─────────────────────────────────────────────────────────

def assert_file_downloaded(filepath, min_size_bytes=1000, max_wait_seconds=60):
    """Wait for a file to appear and reach minimum size."""
    waited = 0
    while waited < max_wait_seconds:
        if os.path.exists(filepath) and os.path.getsize(filepath) >= min_size_bytes:
            logger.info(f"File verified: {filepath} ({os.path.getsize(filepath)} bytes)")
            return filepath
        time.sleep(1)
        waited += 1
    raise AssertionError(
        f"File not downloaded after {max_wait_seconds}s: {filepath}"
    )


_REQUESTS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


def parse_quarter_sort_key(text: str):
    """
    Extract (year, quarter) from a string like 'Q1 2026 Trader Client'.
    Returns a tuple (year, quarter) for sorting — higher is more recent.
    Returns (0, 0) if no match so unrecognised entries sort to the bottom.
    """
    m = re.search(config.REPORT_QUARTER_RE, text, re.IGNORECASE)
    if m:
        quarter, year = int(m.group(1)), int(m.group(2))
        logger.debug(f"  Parsed quarter: Q{quarter} {year}  from: '{text}'")
        return (year, quarter)
    return (0, 0)


def download_pdf_with_requests(pdf_url: str) -> str:
    """
    Stream-download a PDF from pdf_url into DOWNLOAD_DIR using requests.
    Returns the local file path.
    """
    out_filename = f"STCSR_report_{_ts}.pdf"
    out_path = os.path.join(config.DOWNLOAD_DIR, out_filename)

    logger.info(f"Downloading PDF via requests: {pdf_url}")
    response = requests.get(
        pdf_url,
        headers=_REQUESTS_HEADERS,
        stream=True,
        timeout=config.WAIT_TIMEOUT,
    )
    response.raise_for_status()

    with open(out_path, "wb") as fh:
        for chunk in response.iter_content(chunk_size=8192):
            fh.write(chunk)

    logger.info(f"PDF saved -> {out_path} ({os.path.getsize(out_path):,} bytes)")
    assert_file_downloaded(out_path, min_size_bytes=5000, max_wait_seconds=5)
    return out_path


def save_error_screenshot(page, context_tag="error"):
    """Save a screenshot to logs/ on failure."""
    try:
        path = os.path.join(config.BASE_DIR, 'logs', f'error_{_ts}_{context_tag}.png')
        page.screenshot(path=path, full_page=True)
        logger.error(f"Screenshot saved: {path}")
    except Exception as exc:
        logger.warning(f"Could not save screenshot: {exc}")


# ── Download strategies ───────────────────────────────────────────────────────

def try_playwright_download() -> str | None:
    """
    Use Playwright + Chrome to navigate the JS-rendered research page and
    resolve the PDF URL, then hand the actual download off to requests.

    Steps:
      1. Open https://www.aboutschwab.com/research
      2. Dismiss the cookie/consent overlay
      3. Click the first 'Trader Client' report card
      4. Intercept the new tab that opens for 'View Schwab …'
      5. Capture the resolved PDF URL from that tab
      6. Close the browser — download via requests (faster, no browser overhead)

    Returns local file path on success, None on failure.
    """
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError:
        logger.warning("Playwright not available — skipping")
        return None

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="chrome",
            headless=config.HEADLESS_MODE,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        try:
            # ── 1. Navigate to research page ──────────────────────────────────
            logger.info(f"Navigating to {config.BASE_URL}")
            page.goto(config.BASE_URL, wait_until="domcontentloaded",
                      timeout=config.WAIT_TIMEOUT * 1000)
            page.wait_for_load_state("networkidle", timeout=config.WAIT_TIMEOUT * 1000)

            # ── 2. Dismiss consent / cookie overlay ───────────────────────────
            try:
                close_btn = page.get_by_role("button", name="Close")
                close_btn.wait_for(state="visible", timeout=10_000)
                close_btn.click()
                logger.info("Dismissed overlay dialog")
                page.wait_for_timeout(1000)
            except PWTimeout:
                logger.info("No overlay dialog found — continuing")

            # ── 3. Find all Trader Client report cards, pick the latest quarter ─
            logger.info(f"Scanning for all '{config.REPORT_KEYWORD}' report cards...")
            all_links = page.get_by_role("link").all()
            trader_links = [
                lnk for lnk in all_links
                if config.REPORT_KEYWORD.lower() in (lnk.inner_text() or "").lower()
            ]

            if not trader_links:
                raise RuntimeError(
                    f"No report cards found containing '{config.REPORT_KEYWORD}'"
                )

            # Log every candidate with its parsed quarter
            labelled = []
            for lnk in trader_links:
                label = lnk.inner_text().strip()
                key = parse_quarter_sort_key(label)
                logger.info(f"  Found: '{label}'  ->sort key {key}")
                labelled.append((key, label, lnk))

            # Sort descending — highest (year, quarter) first
            labelled.sort(key=lambda x: x[0], reverse=True)
            best_key, best_label, best_link = labelled[0]
            logger.info(f"Selected latest: '{best_label}' (Q{best_key[1]} {best_key[0]})")

            best_link.wait_for(state="visible", timeout=config.WAIT_TIMEOUT * 1000)
            best_link.click()
            logger.info("Clicked report card link")
            page.wait_for_load_state("networkidle", timeout=config.WAIT_TIMEOUT * 1000)

            # ── 4. Intercept the new tab opened by 'View Schwab …' ────────────
            logger.info(f"Looking for view link: '{config.VIEW_LINK_TEXT}'")
            with context.expect_page(timeout=config.WAIT_TIMEOUT * 1000) as new_page_info:
                view_link = page.get_by_role("link", name=config.VIEW_LINK_TEXT).first
                view_link.wait_for(state="visible", timeout=config.WAIT_TIMEOUT * 1000)
                view_link.click()
                logger.info("Clicked 'View Schwab' link — waiting for new tab")

            pdf_page = new_page_info.value
            pdf_page.wait_for_load_state("domcontentloaded",
                                         timeout=config.WAIT_TIMEOUT * 1000)

            # ── 5. Capture resolved PDF URL ───────────────────────────────────
            pdf_url = pdf_page.url
            logger.info(f"Resolved PDF URL: {pdf_url}")

        except Exception as exc:
            logger.error(f"Playwright navigation failed: {exc}")
            save_error_screenshot(page, "playwright")
            return None

        finally:
            context.close()
            browser.close()

    # ── 6. Download via requests (browser already closed) ─────────────────────
    return download_pdf_with_requests(pdf_url)


def try_direct_download() -> str | None:
    """
    Attempt to find the PDF link via requests + BeautifulSoup (no browser needed).
    Works only if the page HTML contains the PDF href without JS rendering.
    Returns local file path on success, None on failure.
    """
    try:
        from bs4 import BeautifulSoup

        logger.info(f"Fetching page HTML: {config.BASE_URL}")
        resp = requests.get(config.BASE_URL, headers=_REQUESTS_HEADERS,
                            timeout=config.WAIT_TIMEOUT)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "lxml")

        # Collect all anchors whose text contains REPORT_KEYWORD and href ends in .pdf
        candidates = []
        for a in soup.find_all("a", href=True):
            text = a.get_text(strip=True)
            href = a["href"]
            if config.REPORT_KEYWORD.lower() in text.lower() and href.lower().endswith(".pdf"):
                key = parse_quarter_sort_key(text)
                full_url = href if href.startswith("http") else f"https://content.schwab.com{href}"
                logger.info(f"  Found in HTML: '{text}'  ->sort key {key}  ->{full_url}")
                candidates.append((key, text, full_url))

        if not candidates:
            logger.info("No PDF links found in static HTML — site likely requires JS")
            return None

        candidates.sort(key=lambda x: x[0], reverse=True)
        best_key, best_label, pdf_url = candidates[0]
        logger.info(f"Selected latest: '{best_label}' (Q{best_key[1]} {best_key[0]})")
        return download_pdf_with_requests(pdf_url)

    except Exception as exc:
        logger.info(f"Direct download failed: {exc}")
        return None


# ── Public entry point ────────────────────────────────────────────────────────

def download() -> str:
    """
    Try each download strategy in order.
    Returns the local file path or raises RuntimeError.
    """
    os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)

    logger.info("Trying direct download...")
    path = try_direct_download()
    if path:
        return path

    logger.info("Trying Playwright (Chrome)...")
    path = try_playwright_download()
    if path:
        return path

    raise RuntimeError("All download strategies failed — check logs/ for details")


# ── Standalone test ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    result = download()
    print(f"\nDownloaded: {result}")
