"""
Downloads several reports from the API, page by page, and saves each one so a
stopped or crashed run can continue where it left off.

    python main.py                          -> every report: download up to MAX_PAGES pages each
    python main.py run 200                  -> every report: only 200 pages each
    python main.py run 200 ProductTestMasterReport TatReport   -> only these reports
    python main.py update                   -> pick up new rows added since last time
    python main.py refresh                  -> full re-download into a .new file, swapped in only when complete
    python main.py refresh 0                -> same, with no page limit (0 = download everything)
    python main.py sync                     -> re-download only the last 60 days and keep older rows
    python main.py sync 30                  -> same, but only the last 30 days
    python main.py sync 60 TatReport        -> sync only the named reports
    python main.py export                   -> write one CSV per report for Power BI
"""
import os, sys, time, csv, base64, json, requests
from pathlib import Path 
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

# ---------------------------------------------------------------- SETTINGS
URL = os.environ["URL"]
BRANCH = os.environ["BRANCH"]
WORKERS = int(os.environ["WORKERS"])
BATCHSIZE= int(os.environ["BATCHSIZE"])
PAGE_SIZE = 50   # rows per request. Do not change after you have started downloading.
MAX_PAGES = None   # pages per report per run (1000 x 50 = 50,000 rows). 0 = no limit.

# Power BI query name -> API report name (the "value"/"tab" in the request body).
# Use None where you don't know the API name yet; those are skipped.
REPORTS = {
    "AccountSalesReport": "mis_account_sales_report",
    "ApplicationUserDetailReport": "mis_application_user_details_report",
    "ProductTestMasterReport": "mis_product_test_master_report",
    "QualitekBBSRDailyInvoiceChart": "mis_qualitek_bbsr_daily_invoice_chart",
    "ParameterWiseEquipementPrice": "mis_parameter_wise_equipment_price",
    "DailyOrderBooking": "mis_daily_order_booking",
    "DispatchPendencyReport": "mis_dispatch_pendency_report",
    "OrderTestParameterReport": "mis_order_test_parameter_report",
    "ReportAmendment": "mis_report_amendment",
    "DailyInvoiceChart": "mis_daily_invoice_chart",
    "SalesReport": "mis_sales_report",
    "TatReport": "mis_tat_report",
    "CustomerContact": "mis_customer_contact",
    "CustomerAccountMaster": "customer_account_master_mis",
    "DailyOrderBookingRT": "mis_daily_order_booking_rt",
    "AccountSalesReportRT": "mis_account_sales_report_rt",
}

USER = os.getenv("API_USER_ID")
PASSWORD = os.getenv("API_PASSWORD")
if not USER or not PASSWORD:
    sys.exit("API_USER_ID / API_PASSWORD not found. Check the .env file.")

DATA_DIR = Path(os.getenv("DATA_DIR", HERE / "fetched_data"))   # change in .env to use another location
RAW_DIR = DATA_DIR / "raw_fetched"   # saved pages (the script's memory)
CSV_DIR = DATA_DIR / "csv_fetched"   # CSV files that Power BI reads
RAW_DIR.mkdir(parents=True, exist_ok=True)
CSV_DIR.mkdir(parents=True, exist_ok=True)
RESUME_WITHIN_HOURS = 12   # resume an unfinished refresh only if it was last written this recently
SYNC_DAYS = 60   # sync mode re-downloads rows created in the last 60 days

def save_file(report):
    return RAW_DIR / f"{report}_{BRANCH}.jsonl"   # one line = one downloaded page


def csv_file(report):
    return CSV_DIR / f"{report}_{BRANCH}.csv"


# ---------------------------------------------------------------- LOGIN
_token = {"value": None}


def login():
    """Log in, remember the token and return it."""
    credentials = json.dumps({"userId": USER, "password": PASSWORD}, separators=(",", ":"))
    body = base64.b64encode(credentials.encode()).decode()
    r = requests.post(f"{URL}/rest/login/signIn", data=body,
                      headers={"Content-Type": "text/plain"}, timeout=60)
    r.raise_for_status()
    _token["value"] = r.json()["token"]
    return _token["value"]


# ---------------------------------------------------------------- ONE PAGE
def fetch_page(report, page_number):
    """Ask the API for one page of rows. Empty list = no more data."""
    body = {
        "key": BRANCH, "key2": "ITC", "value": report,
        "log": {"userId": USER, "appId": "ITC", "refCode": BRANCH},
        "crList": [], "module": "MISREPORT", "tab": report, "gdAll": False,
        "pageNo": page_number, "pageSize": PAGE_SIZE, "lastId": None,
    }
    for attempt in range(1, 5):
        try:
            token = _token["value"] or login()
            r = requests.post(f"{URL}/rest/rpts/gd/null",
                              headers={"Authorization": "Bearer " + token},
                              json=body, timeout=180)
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(5 * attempt)
            continue
        if r.status_code == 401 and attempt < 4:      # token expired: log in again
            _token["value"] = None
            continue
        if (r.status_code >= 500 or r.status_code == 429) and attempt < 4:      # server hiccup: wait and retry
            time.sleep(5 * attempt)
            continue
        r.raise_for_status()
        return r.json().get("data") or []

def fetch_batch(report, start, count):
    """Fetch pages start..start+count-1 in parallel. Results come back in page order."""
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        batch = list(pool.map(lambda p: fetch_page(report, p), range(start, start + count)))
    # An empty page followed by non-empty ones means the server hiccuped, not that the data ended.
    empty = next((i for i, rows in enumerate(batch) if not rows), None)
    if empty is not None and any(batch[empty + 1:]):
        raise RuntimeError(f"page {start + empty} came back empty but later pages did not; not saving")
    return batch

# ---------------------------------------------------------------- SAVED PAGES
def load_saved_pages(report):
    pages = []
    path = save_file(report)
    if path.exists():
        for line in open(path, encoding="utf-8"):
            try:
                pages.append(json.loads(line))
            except ValueError:
                break   # half-written last line: ignore it
    return pages


def rewrite_save_file(report, pages):
    with open(save_file(report), "w", encoding="utf-8") as f:
        for page in pages:
            f.write(json.dumps(page) + "\n")


# ---------------------------------------------------------------- DOWNLOAD

def download(report, update, max_pages):
    pages = load_saved_pages(report)
    if update and pages:
        pages.pop()   # last page may have been partly full: fetch it again
    rewrite_save_file(report, pages)

    page_number = len(pages)
    downloaded = 0
    print(f"  starting at page {page_number} ({WORKERS} workers)")
    login()   # log in once before the threads start
    with open(save_file(report), "a", encoding="utf-8") as f:
        while not max_pages or downloaded < max_pages:
            count = WORKERS * BATCHSIZE
            if max_pages:
                count = min(count, max_pages - downloaded)
            for rows in fetch_batch(report, page_number, count):
                if not rows:
                    print(f"  finished. Last page was {page_number - 1}")
                    return
                f.write(json.dumps(rows) + "\n")
                f.flush()   # checkpoint, always in page order
                page_number += 1
                downloaded += 1
            print(f"  saved up to page {page_number}")
        print(f"  reached {max_pages} pages for this run (now at page {page_number})")


# ---------------------------------------------------------------- REFRESH

def snapshot_ok(path):
    stamps = {str(r.get("createdDate")) for line in open(path, encoding="utf-8") for r in json.loads(line)}
    return len(stamps) <= 1


def refresh(report, max_pages):
    new = Path(str(save_file(report)) + ".new")
    if new.exists() and time.time() - new.stat().st_mtime > RESUME_WITHIN_HOURS * 3600:
        new.unlink()                                  # too old to trust: start over
        print("  old unfinished refresh discarded")
    pages = []
    if new.exists():                                  # continue an unfinished refresh
        for line in open(new, encoding="utf-8"):
            try:
                pages.append(json.loads(line))
            except ValueError:
                break
    with open(new, "w", encoding="utf-8") as f:       # keep only the complete pages
        for page in pages:
            f.write(json.dumps(page) + "\n")

    page_number, fetched, finished = len(pages), 0, False
    print(f"  refresh starting at page {page_number}")
    login()
    with open(new, "a", encoding="utf-8") as f:
        while not finished and (not max_pages or fetched < max_pages):
            count = WORKERS * 4
            if max_pages:
                count = min(count, max_pages - fetched)
            for rows in fetch_batch(report, page_number, count):
                if not rows:
                    finished = True
                    break
                f.write(json.dumps(rows) + "\n")
                f.flush()
                page_number += 1
                fetched += 1
            print(f"  fetched up to page {page_number}")
            
    if finished:                                      # swap in only when everything is downloaded
        if not snapshot_ok(new):
            raise RuntimeError("download mixes two snapshots, not replaced. Run refresh again after the rebuild finishes")
        os.replace(new, save_file(report))
        print(f"  refreshed. {page_number} pages")
    else:
        print(f"  {page_number} pages so far. Run refresh again to continue")



# ---------------------------------------------------------------- EXPORT
def flatten(record, prefix=""):
    """category -> category.name; nested _id dropped; lists become text."""
    flat = {}
    for key, value in record.items():
        if key == "_id" and prefix:
            continue
        if isinstance(value, dict):
            flat.update(flatten(value, f"{prefix}{key}."))
        elif isinstance(value, list):
            if all(not isinstance(x, (dict, list)) for x in value):
                flat[prefix + key] = ", ".join(str(x) for x in value)
            else:
                flat[prefix + key] = json.dumps(value)
        else:
            flat[prefix + key] = value
    return flat


def export_csv(report):
    rows = [flatten(row) for page in load_saved_pages(report) for row in page]
    if not rows:
        print("  nothing to export yet")
        return
    columns = list(dict.fromkeys(key for row in rows for key in row))
    tmp = str(csv_file(report)) + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, columns, restval="")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, csv_file(report))   # swap in only when the file is complete
    print(f"  {len(rows)} rows written to {csv_file(report).name}")



def created(row):
    return int(row["_id"][:8], 16)          # creation time hidden inside the _id


def sync(report, days):
    cutoff = time.time() - days * 86400
    fresh, page_number, last = [], 0, None
    while True:
        rows = fetch_page(report, page_number)
        if not rows:
            break
        for r in rows:
            if last is not None and created(r) > last + 1:
                raise RuntimeError("API order is not newest-first, so sync is not safe. Use refresh")
            last = created(r)
        fresh.extend(rows)
        page_number += 1
        if all(created(r) < cutoff for r in rows):     # whole page is older than the window
            break
    old = [r for page in load_saved_pages(report) for r in page]
    kept = [r for r in old if created(r) < cutoff]     # older rows stay as they are
    window = [r for r in fresh if created(r) >= cutoff]
    merged = window + kept
    size = PAGE_SIZE or 25
    tmp = Path(str(save_file(report)) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for i in range(0, len(merged), size):
            f.write(json.dumps(merged[i:i + size]) + "\n")
    os.replace(tmp, save_file(report))                 # swap in only when complete
    print(f"  sync: {len(window)} rows in the last {days} days (was {len(old) - len(kept)}), "
          f"{len(kept)} older rows kept, {page_number} pages read")


# ---------------------------------------------------------------- START HERE
mode = sys.argv[1] if len(sys.argv) > 1 else "run"
max_pages = int(sys.argv[2]) if len(sys.argv) > 2 else MAX_PAGES
only = sys.argv[3:]   # optional: names of the reports to process

failed = []
for name, report in REPORTS.items():
    if only and name not in only:
        continue
    print(f"\n{name}")
    if not report:
        print("  skipped: API report name not set yet")
        continue
    try:
        if mode == "export":
            export_csv(report)
        elif mode == "refresh":
            refresh(report, max_pages)
        elif mode == "sync":
            sync(report, max_pages or SYNC_DAYS)
        else:
            download(report, update=(mode == "update"), max_pages=max_pages)
    except Exception as e:   # one broken report must not stop the others
        print(f"  FAILED: {e}")
        failed.append(name)

print("\nDone." + (f" Failed: {', '.join(failed)}" if failed else ""))


if failed:
    sys.exit(1)