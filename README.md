# AliExpress to eBay UK Draft CSV Tool

Build an eBay UK draft-upload CSV from a list of AliExpress product links.

The script extracts product titles, prices, details, image URLs and suggested categories, then writes rows into the official eBay UK draft-listing CSV format. It does not log into eBay, publish listings, bypass CAPTCHA, or place orders.

## Files

- `aliexpress_to_ebay_uk_drafts.py` - main script
- `input_links.example.csv` - safe starter input file
- `ebay_uk_draft_template.csv` - eBay UK draft-upload template
- `category_rules.csv` - editable keyword rules for category detection
- `.env.example` - local configuration template
- `requirements.txt` - Python dependencies

Generated files such as `input_links.csv`, `output_ebay_uk_drafts.csv`, `research_output.csv`, and `image_audit.csv` are ignored by Git so product data and upload outputs stay local.

## Setup

Create and activate a virtual environment:

```bash
python -m venv venv
source venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
playwright install chromium
```

Create local config and input files:

```bash
cp .env.example .env
cp input_links.example.csv input_links.csv
```

Optional local description generation uses Ollama. Install Ollama from https://ollama.com/download, then run:

```bash
ollama pull llama3.2:3b
```

## Configuration

Edit `.env` for local settings:

```bash
DESCRIPTION_PROVIDER=ollama
OLLAMA_DESCRIPTION_MODEL=llama3.2:3b
USE_OLLAMA_CATEGORY=true
HEADLESS=true
PAGE_LOAD_WAIT_SECONDS=3
IMAGE_RETRY_WAIT_SECONDS=4
MIN_PRODUCT_IMAGE_DIMENSION=300
IMAGE_MIN_SUCCESS_COUNT=3
IMAGE_SCROLL_STEPS=8
```

Set `HEADLESS=false` if AliExpress needs login, cookies, or CAPTCHA handling.

## Usage

Add product rows to `input_links.csv`.

Run a quick image audit before creating the eBay file:

```bash
python aliexpress_to_ebay_uk_drafts.py --check-images
```

This creates `image_audit.csv`. Rows marked `LOW` need manual checking.

Check local description/category setup:

```bash
python aliexpress_to_ebay_uk_drafts.py --check-ai
```

Create the eBay draft CSV:

```bash
python aliexpress_to_ebay_uk_drafts.py
```

Upload `output_ebay_uk_drafts.csv` in eBay Seller Hub, then review every draft before publishing.

## Review Checklist

- Confirm each title, photo set, category, price and quantity.
- Check item specifics in eBay before publishing.
- Add shipping, return and business policy details in eBay.
- Review `research_output.csv` for extracted source details and notes.
- Keep API keys, `.env`, generated CSVs and real product lists private.
