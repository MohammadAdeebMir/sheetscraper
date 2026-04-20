#!/usr/bin/env python3
"""
Google Sheet Bulk Downloader
-----------------------------
Reads ALL links from a public Google Sheet and downloads them.
Supports: PDFs, Drive files, YouTube links (lists them), and more.

INSTALL:
  pip install requests beautifulsoup4

USAGE:
  # Basic - just give the sheet URL
  python sheet_downloader.py "https://docs.google.com/spreadsheets/..."

  # With cookies (if links need login)
  python sheet_downloader.py "https://docs.google.com/..." -c cookies.json

  # Custom output folder
  python sheet_downloader.py "https://docs.google.com/..." -o ~/storage/downloads/jee

HOW IT WORKS:
  1. Converts your sheet URL to CSV format automatically
  2. Extracts every link from every cell
  3. Downloads PDFs and files directly
  4. Lists YouTube / unsupported links separately
"""

import os
import re
import sys
import csv
import time
import json
import argparse
import requests
from io import StringIO
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote, parse_qs
from concurrent.futures import ThreadPoolExecutor, as_completed
from bs4 import BeautifulSoup


# ── Cookie loader ──────────────────────────────────────────────────────────────

def load_cookies(cookie_path: str) -> dict:
    path = Path(cookie_path)
    if not path.exists():
        print(f"❌ Cookie file not found: {cookie_path}")
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    cookies = {}
    if isinstance(data, list):
        for c in data:
            if "name" in c and "value" in c:
                cookies[c["name"]] = c["value"]
    elif isinstance(data, dict):
        cookies = data
    print(f"  🍪  Loaded {len(cookies)} cookie(s)")
    return cookies


# ── Sheet URL converter ────────────────────────────────────────────────────────

def to_csv_url(sheet_url: str) -> list[str]:
    """
    Convert any Google Sheet URL to CSV export URL(s).
    Returns list of CSV URLs (one per sheet/tab).
    """
    csv_urls = []

    # Already a pubhtml URL → convert to CSV
    if "pubhtml" in sheet_url or "/pub" in sheet_url:
        # Extract the base published URL
        base = sheet_url.split("/pub")[0] + "/pub"
        # Try to get all sheets by fetching the HTML first and finding gid params
        try:
            r = requests.get(sheet_url, timeout=10)
            soup = BeautifulSoup(r.text, "html.parser")
            # Find sheet tabs
            tabs = soup.find_all("li", {"id": re.compile(r"sheet-button-\d+")})
            if tabs:
                for tab in tabs:
                    gid = tab["id"].replace("sheet-button-", "")
                    csv_urls.append(f"{base}?output=csv&gid={gid}")
            else:
                csv_urls.append(f"{base}?output=csv")
        except Exception:
            csv_urls.append(f"{base}?output=csv")

    # Regular sheet URL → convert to export
    elif "spreadsheets/d/" in sheet_url:
        match = re.search(r"/d/([a-zA-Z0-9_-]+)", sheet_url)
        if match:
            sheet_id = match.group(1)
            csv_urls.append(
                f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv"
            )

    # /e/ published URL
    elif "spreadsheets/u/0/d/e/" in sheet_url or "spreadsheets/d/e/" in sheet_url:
        match = re.search(r"/d/e/([a-zA-Z0-9_-]+)", sheet_url)
        if match:
            pub_id = match.group(1)
            base = f"https://docs.google.com/spreadsheets/d/e/{pub_id}/pub"
            csv_urls.append(f"{base}?output=csv")

    if not csv_urls:
        print("❌ Could not parse Google Sheet URL.")
        print("   Make sure it's a public sheet.")
        sys.exit(1)

    return csv_urls


# ── Link extractor ─────────────────────────────────────────────────────────────

URL_PATTERN = re.compile(
    r'https?://[^\s\'"<>)}\]]+',
    re.IGNORECASE
)

def extract_links_from_csv(csv_url: str, session: requests.Session) -> list[str]:
    """Download CSV and extract all URLs from all cells."""
    try:
        r = session.get(csv_url, timeout=15)
        r.raise_for_status()
    except Exception as e:
        print(f"⚠️  Could not fetch sheet CSV: {e}")
        return []

    links = []
    seen  = set()
    reader = csv.reader(StringIO(r.text))
    for row in reader:
        for cell in row:
            cell = cell.strip()
            # Find all URLs in this cell
            found = URL_PATTERN.findall(cell)
            for url in found:
                url = url.rstrip(".,;)")
                if url not in seen:
                    seen.add(url)
                    links.append(url)

    return links


# ── Link classifier ────────────────────────────────────────────────────────────

def classify_link(url: str) -> str:
    """
    Returns: 'pdf', 'drive', 'youtube', 'selfstudys', 'other'
    """
    u = url.lower()
    if u.endswith(".pdf") or "pdf" in u:
        return "pdf"
    if "drive.google.com" in u:
        return "drive"
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "selfstudys.com" in u:
        return "selfstudys"
    return "other"


def drive_to_direct(url: str) -> str:
    """Convert Google Drive share link to direct download link."""
    # https://drive.google.com/file/d/FILE_ID/view
    match = re.search(r"/file/d/([a-zA-Z0-9_-]+)", url)
    if match:
        file_id = match.group(1)
        return f"https://drive.google.com/uc?export=download&id={file_id}"
    # https://drive.google.com/open?id=FILE_ID
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    if "id" in params:
        file_id = params["id"][0]
        return f"https://drive.google.com/uc?export=download&id={file_id}"
    return url


# ── Downloader ─────────────────────────────────────────────────────────────────

def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = name.strip(". ")
    return name[:180] or "document"


def get_filename_from_response(resp: requests.Response, url: str, index: int) -> str:
    """Try to get a good filename from Content-Disposition or URL."""
    cd = resp.headers.get("Content-Disposition", "")
    match = re.search(r'filename[^;=\n]*=["\']?([^"\';\n]+)', cd)
    if match:
        return sanitize_filename(unquote(match.group(1).strip()))

    path = unquote(urlparse(url).path)
    name = os.path.basename(path)
    if name and "." in name:
        return sanitize_filename(name)

    # Fallback
    ct = resp.headers.get("Content-Type", "")
    ext = ".pdf" if "pdf" in ct else ".bin"
    return f"file_{index:03d}{ext}"


def download_file(item: dict, output_dir: Path, session: requests.Session, delay: float) -> str:
    url      = item["url"]
    index    = item["index"]
    kind     = item["kind"]

    # Convert Drive links
    if kind == "drive":
        url = drive_to_direct(url)

    try:
        if delay > 0:
            time.sleep(delay)

        resp = session.get(url, timeout=30, stream=True, allow_redirects=True)
        resp.raise_for_status()

        content_type = resp.headers.get("Content-Type", "")
        if "text/html" in content_type and "pdf" not in content_type:
            return f"⚠️  [{index}] Skipped (HTML page, not a file): {url[:60]}"

        filename = get_filename_from_response(resp, url, index)
        dest = output_dir / filename

        counter = 1
        while dest.exists():
            stem = Path(filename).stem
            ext  = Path(filename).suffix
            dest = output_dir / f"{stem}_{counter}{ext}"
            counter += 1

        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)

        size_kb = dest.stat().st_size / 1024
        return f"✅ [{index}] {dest.name}  ({size_kb:.1f} KB)"

    except requests.RequestException as e:
        return f"❌ [{index}] Failed: {url[:60]} → {e}"


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Bulk-download everything linked in a Google Sheet."
    )
    parser.add_argument("url",
                        help="Google Sheet URL (must be publicly published)")
    parser.add_argument("-c", "--cookies",
                        default=None,
                        help="Path to cookies.json (if links need login)")
    parser.add_argument("-o", "--output",
                        default="./sheet_downloads",
                        help="Output folder (default: ./sheet_downloads)")
    parser.add_argument("--workers",
                        type=int, default=4,
                        help="Parallel download threads (default: 4)")
    parser.add_argument("--delay",
                        type=float, default=0.5,
                        help="Delay between requests (default: 0.5s)")
    args = parser.parse_args()

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Session ────────────────────────────────────────────────────────────────
    session = requests.Session()
    session.headers.update({
        "User-Agent":      ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/120.0.0.0 Safari/537.36"),
        "Accept":          "text/html,application/xhtml+xml,application/pdf,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    })

    if args.cookies:
        cookies = load_cookies(args.cookies)
        session.cookies.update(cookies)
        print("  ✅  Cookies loaded!\n")

    # ── Step 1: Get CSV URLs ───────────────────────────────────────────────────
    print(f"\n📊 Reading sheet...")
    csv_urls = to_csv_url(args.url)
    print(f"   Found {len(csv_urls)} tab(s) in sheet")

    # ── Step 2: Extract all links ──────────────────────────────────────────────
    all_links = []
    for csv_url in csv_urls:
        links = extract_links_from_csv(csv_url, session)
        all_links.extend(links)

    # Deduplicate
    seen = set()
    unique_links = []
    for l in all_links:
        if l not in seen:
            seen.add(l)
            unique_links.append(l)

    print(f"   Extracted {len(unique_links)} unique link(s)\n")

    if not unique_links:
        print("❌ No links found in sheet.")
        print("   Make sure the sheet is published publicly (File → Share → Publish to web)")
        return

    # ── Step 3: Classify links ─────────────────────────────────────────────────
    downloadable = []
    youtube_links = []
    other_links   = []

    for i, url in enumerate(unique_links, 1):
        kind = classify_link(url)
        if kind in ("pdf", "drive", "selfstudys"):
            downloadable.append({"url": url, "index": i, "kind": kind})
        elif kind == "youtube":
            youtube_links.append(url)
        else:
            other_links.append(url)

    print(f"  📥 Downloadable  : {len(downloadable)}")
    print(f"  🎬 YouTube links : {len(youtube_links)}")
    print(f"  🔗 Other links   : {len(other_links)}")

    # Save YouTube links to a text file for reference
    if youtube_links:
        yt_file = output_dir / "youtube_links.txt"
        with open(yt_file, "w") as f:
            f.write("\n".join(youtube_links))
        print(f"\n  📄 YouTube links saved to: {yt_file}")

    if not downloadable:
        print("\n⚠️  Nothing to download.")
        return

    # ── Step 4: Preview ────────────────────────────────────────────────────────
    print(f"\n{'#':<5} {'Type':<12} URL")
    print("─" * 90)
    for item in downloadable:
        print(f"  {item['index']:<3} {item['kind']:<12} {item['url'][:65]}")

    print(f"\n📥 Downloading {len(downloadable)} file(s) → {output_dir.resolve()}")
    print(f"   Threads : {args.workers} | Delay: {args.delay}s\n")

    # ── Step 5: Download ───────────────────────────────────────────────────────
    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(download_file, item, output_dir, session, args.delay): item
            for item in downloadable
        }
        for i, future in enumerate(as_completed(futures), 1):
            msg = future.result()
            print(f"  [{i:>3}/{len(downloadable)}] {msg}")
            results.append(msg)

    # ── Step 6: Summary ────────────────────────────────────────────────────────
    success = sum(1 for r in results if r.startswith("✅"))
    skipped = sum(1 for r in results if r.startswith("⚠️"))
    failed  = sum(1 for r in results if r.startswith("❌"))

    print(f"\n{'═' * 55}")
    print(f"  📊  {success} downloaded  |  {skipped} skipped  |  {failed} failed")
    print(f"  📁  Saved to: {output_dir.resolve()}")
    print(f"{'═' * 55}\n")


if __name__ == "__main__":
    main()
