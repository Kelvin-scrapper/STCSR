#!/usr/bin/env python3
import sys
import logging

import scraper
import extractor

logger = logging.getLogger(__name__)


def main() -> int:
    """Run the full pipeline. Returns 0 on success, 1 on failure."""
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )

    try:
        logger.info("=== STCSR pipeline started ===")

        logger.info("Step 1: Downloading...")
        pdf_path = scraper.download()

        logger.info("Step 2: Extracting...")
        df = extractor.extract(pdf_path)

        if df.empty:
            logger.error("No data extracted -- aborting")
            return 1

        logger.info("Step 3: Writing output...")
        extractor.write_excel(df)

        logger.info("=== STCSR pipeline completed successfully ===")
        return 0

    except Exception as exc:
        logger.exception(f"Pipeline failed: {exc}")
        return 1


if __name__ == '__main__':
    sys.exit(main())
