"""
Reads the portal's MongoDB directly (no API) and writes one CSV per collection for Power BI.
There are no other saved files: the CSV itself is the saved data. Each CSV is built in a
temporary file and swapped in only when it is complete, so Power BI never sees a half-written file.

    python main.py                          -> same as "refresh" (all reports: the 6 main ones and the other collections)
    python main.py check                    -> test the connection, show document counts
    python main.py refresh                  -> read every document and rewrite the CSV
    python main.py refresh --fresh          -> same, but ignore any saved progress and start over
    python main.py sync                     -> re-read only the last 60 days and merge them into the existing CSV
    python main.py sync --days 30           -> same, but only the last 30 days
    python main.py refresh --main           -> only the 6 main MIS reports
    python main.py refresh --collections    -> only the other collections (not the main reports)
    python main.py sync --main              -> same options work with sync and check (--main / --collections)
    python main.py refresh --only DataOutInvoiceCollection   -> only the named reports (from either group)
    python main.py refresh --limit 500      -> test: first 500 documents per report, written to <name>.test.csv
    
Resuming a stopped refresh:
    Documents are read in _id order, BATCH (100,000) per query. If the connection drops, the read
    waits and continues from the last document (up to MAX_RETRIES times). If the run is stopped
    (Ctrl+C, an error, a crash), progress is kept in <name>.csv.rows.tmp and <name>.csv.state in
    the csv folder, and the next "refresh" continues from there. An unfinished refresh older than
    RESUME_WITHIN_HOURS (12) is discarded and starts over. The existing CSV is replaced only when
    the whole read has finished, so Power BI always sees a complete file. "sync" does not resume;
    it is short enough to simply run again. Test runs (--limit) never resume.

Timing:
    Each collection prints how long it took, and a summary (slowest first) with the total time
    is printed at the end. A resumed run only times the current session.

Needed in .env:
    MONGO_URI=mongodb://user:password@host:27017/?authSource=admin&directConnection=true
        (directConnection=true is needed when the server's replica-set members use internal
         hostnames that this machine cannot resolve)
    MONGO_DB=your_database_name
    BRANCH=ITC02                                   (used in the file names)
Optional in .env:
    DATA_DIR=D:\\Work\\PowerBI_project\\data         (default: data next to this file)

Install:  pip install pymongo python-dotenv
"""

import os, sys, csv, json, time, argparse, datetime as dt, logging
from pathlib import Path
from dotenv import load_dotenv
from pymongo import MongoClient
from bson import ObjectId
from bson.decimal128 import Decimal128
from pymongo.errors import AutoReconnect, NetworkTimeout, CursorNotFound

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")
csv.field_size_limit(2**31 - 1)   # some columns hold long JSON text; the default limit is too small

# ---------------------------------------------------------------- SETTINGS
MONGO_URI = os.environ["MONGO_URI"]
MONGO_DB = os.environ["MONGO_DB"]
BRANCH = os.environ["BRANCH"]
SYNC_DAYS = 60   # sync re-reads documents created in the last 60 days
SYNC_DATE_FIELD = {
    "MISSalesReport": "invoice_date",
}

DATA_DIR = Path(os.getenv("DATA_DIR", HERE / "data"))
CSV_DIR = DATA_DIR / "csv"   # CSV files that Power BI reads
CSV_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = DATA_DIR / "refresh.log"
logging.basicConfig(filename=LOG_FILE, level=logging.INFO, encoding="utf-8",
                    format="%(asctime)s | %(levelname)-5s | %(message)s")
log = logging.getLogger("refresh")

BATCH = 100000
MAX_RETRIES = 8
RESUME_WITHIN_HOURS = 12

# Power BI query name -> MongoDB collection name (the CSV is named after the collection).

MAIN_REPORTS = {
    "MISDailyOrderBooking":"itclabs_prod_data_out_invoiced_order",
    "MISTATReport":"itclabs_prod_final_data_out_tatReport_collection",
    "MISParameterWiseEquipmentPrice":"itclabs_prod_data_out_parameter_equipment_price", 
    "ProductTestMasterMISReport":"itclabs_prod_product_test_master_collection",
    "MISQualitekBBSRAccountSalesReport":"bbsr_prod_data_out_account_sales_collection",
    "MISSalesReport":"itclabs_prod_final_data_out_sales_collection",
}

COLLECTIONS = {
    "BBSRDataOutDailyInvoiceCollection": "bbsr_data_out_daily_invoice_collection",
    "BBSRProdFinalDailyInvoiceChartCollection": "bbsr_prod_final_daily_invoice_chart_collection",
    "ApplicationUserCollection": "itclabs_prod_application_user_collection",
    "CustomerContactCollection": "itclabs_prod_customer_contact_collection",
    "CustomerMasterCollection": "itclabs_prod_customer_master_collection",
    "DataOutAccountSalesCollection": "itclabs_prod_data_out_account_sales_collection",
    "DataOutInvoiceCollection": "itclabs_prod_data_out_invoice_collection",
    "DataoutInvoiceSalesCollection": "itclabs_prod_data_out_invoice_sales_collection",
    "DataOutOrderCollection": "itclabs_prod_data_out_order_collection",
    "FinalTravelPlanCollection": "itclabs_prod_final_travel_plan_collection",
    "InvoiceDataOutTATReportCollection": "itclabs_prod_invoice_data_out_tatReport_collection",
    "OrderOTPJoiningDetailsCollection": "itclabs_prod_order_otp_joining_details_collection",
    "TATReportOrderCollection": "itclabs_prod_tat_report_order_collection",
    "TravelCustomerVisitCollection": "itclabs_prod_travel_customer_visit_collection",
    "TravelPlanCollection": "itclabs_prod_travel_plan_collection",
    "TruckSealingMIS": "itclabs_prod_truck_sealing_mis",
    "RequestQuoteParametersDetails": "itclabs_prod_request_quote_parameters_details",
    "DataOutOTPCollection":"itclabs_prod_data_out_OTP_collection",
}


def csv_file(collection, test=False):
    return CSV_DIR / f"{collection}_{BRANCH}{'.test' if test else ''}.csv"


# ---------------------------------------------------------------- FLATTEN
def to_text(value):
    """MongoDB types that the csv module cannot write as they are."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, (ObjectId, Decimal128)):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    return value


def flatten(record, prefix=""):
    """category -> category.name; nested _id dropped; lists become text."""
    flat = {}
    for key, value in record.items():
        if key == "_id" and prefix:                             #drops the ._id from the branches from the columns, keeps the others.
            continue
        if isinstance(value, dict):
            flat.update(flatten(value, f"{prefix}{key}."))
        elif isinstance(value, list):
            if all(not isinstance(x, (dict, list)) for x in value):
                flat[prefix + key] = ", ".join(str(to_text(x) if x is not None else "") for x in value)
            else:
                flat[prefix + key] = json.dumps(value, default=str)
        else:
            flat[prefix + key] = to_text(value)
    return flat


def created(row):
    if not ObjectId.is_valid(row["_id"]):
        raise RuntimeError("_id is not an ObjectId, so sync is not safe. Use refresh")
    return int(row["_id"][:8], 16)          # creation time hidden inside the _id


# ---------------------------------------------------------------- WRITE THE CSV
def write_csv(rows_tmp, columns, final):
    """Pass 2: write the CSV with the complete header, then swap it in. Returns the row count."""
    tmp = Path(str(final) + ".tmp")
    count = 0
    try:
        with open(rows_tmp, encoding="utf-8") as src, \
                open(tmp, "w", newline="", encoding="utf-8-sig") as out:
            writer = csv.DictWriter(out, list(columns), restval="")
            writer.writeheader()
            for line in src:
                writer.writerow(json.loads(line))
                count += 1
        os.replace(tmp, final)                     # swap in only when the file is complete
        return count
    finally:
        if tmp.exists():
            tmp.unlink()


# ---------------------------------------------------------------- READ WITH RETRY
def read_docs(coll, query=None, limit=0, after=None):
    """Yields documents in _id order, BATCH per query. If the connection drops, it waits and
    continues after the last document already yielded, so nothing is read twice or lost."""
    query = query or {}
    last_id, yielded, retries = after, 0, 0
    while True:
        want = BATCH if not limit else min(BATCH, limit - yielded)
        if want <= 0:
            return
        q = dict(query)
        if last_id is not None:
            q["_id"] = {**query.get("_id", {}), "$gt": last_id}   # keeps a $gte bound from sync
        n = 0
        try:
            for doc in coll.find(q).sort("_id", 1).limit(want):
                yield doc
                last_id = doc["_id"]
                yielded += 1
                n += 1
        except (AutoReconnect, NetworkTimeout, CursorNotFound) as e:
            retries += 1
            if retries > MAX_RETRIES:
                raise
            wait = min(60, 2 ** retries)
            print(f"  connection problem ({e.__class__.__name__}), retry {retries} in {wait}s "
                  f"after {yielded} documents")
            time.sleep(wait)
            continue
        retries = 0
        if n < want:           # fewer than a full batch: the collection is finished
            return

# ---------------------------------------------------------------- REFRESH
def refresh(db, collection, limit, fresh=False):
    """Read every document and rewrite the CSV. If the run is stopped, the next run continues
    where it left off. Progress is kept in <csv>.rows.tmp (the flattened rows) and <csv>.state."""
    final = csv_file(collection, test=bool(limit))
    rows_tmp = Path(str(final) + ".rows.tmp")
    state_file = Path(str(final) + ".state")

    columns, count, last_id, offset = {}, 0, None, 0

    resumed = False
    if (not (limit or fresh) and state_file.exists() and rows_tmp.exists() and time.time() - rows_tmp.stat().st_mtime < RESUME_WITHIN_HOURS * 3600):
        st = json.loads(state_file.read_text(encoding="utf-8"))
        if rows_tmp.stat().st_size >= st["offset"]:
            last_id = ObjectId(st["last_id"])
            offset, count = st["offset"], st["count"]
            columns = dict.fromkeys(st["columns"])
            os.truncate(rows_tmp, offset)          # drop any rows written after the last checkpoint
            resumed = True
            print(f"  resuming after {count} documents already saved")
    if not resumed:
        rows_tmp.unlink(missing_ok=True)
        state_file.unlink(missing_ok=True)

    def save_state(f):
        f.flush()
        os.fsync(f.fileno())                       # rows are on disk before the state says so
        tmp = Path(str(state_file) + ".tmp")
        tmp.write_text(json.dumps({"last_id": str(last_id), "offset": offset, "count": count,
                                   "columns": list(columns)}), encoding="utf-8")
        os.replace(tmp, state_file)

    # Pass 1: read every document once, flatten it and note every column that appears.
    done = False
    with open(rows_tmp, "ab") as f:
        try:
            for doc in read_docs(db[collection], limit=limit, after=last_id):
                row = flatten(doc)
                for key in row:
                    columns.setdefault(key, None)
                offset += f.write((json.dumps(row, default=str) + "\n").encode("utf-8"))
                last_id = doc["_id"]
                count += 1
                if count % BATCH == 0:
                    print(f"  {count} documents read")
                    if not limit:
                        save_state(f)
            done = True
        finally:
            if not done and not limit and last_id is not None:
                save_state(f)                      # stopped or failed: keep the progress

    if count == 0:
        print("  nothing to export (no documents), existing CSV left as it is")
        rows_tmp.unlink(missing_ok=True)
        state_file.unlink(missing_ok=True)
        return 0
    write_csv(rows_tmp, columns, final)
    rows_tmp.unlink(missing_ok=True)               # finished: remove the progress files
    state_file.unlink(missing_ok=True)
    print(f"  refreshed. {count} rows, {len(columns)} columns written to {final.name}")
    return count

# ---------------------------------------------------------------- SYNC
def sync(db, collection, days):
    """Re-read the last N days from MongoDB and merge them into the existing CSV."""
    final = csv_file(collection)
    if not final.exists():
        raise RuntimeError("no CSV yet. Run refresh first")
    cutoff = int(time.time() - days * 86400)
    since = ObjectId.from_datetime(dt.datetime.fromtimestamp(cutoff, dt.timezone.utc))
    rows_tmp = Path(str(final) + ".rows.tmp")

    window = kept = 0
    try:
        with open(rows_tmp, "w", encoding="utf-8") as out, \
                open(final, newline="", encoding="utf-8-sig") as old:
            reader = csv.DictReader(old)
            columns = dict.fromkeys(reader.fieldnames or [])   # keep the existing column order
            for doc in read_docs(db[collection], {"_id": {"$gte": since}}):
                row = flatten(doc)
                created(row)                       # stops with an error if _id is not an ObjectId
                for key in row:
                    columns.setdefault(key, None)
                out.write(json.dumps(row, default=str) + "\n")
                window += 1
            for row in reader:
                row.pop(None, None)                # ignore any stray extra fields
                if created(row) < cutoff:          # older rows stay as they are
                    out.write(json.dumps(row) + "\n")
                    kept += 1
        write_csv(rows_tmp, columns, final)        # the old CSV is closed by now, so it can be replaced
        print(f"  sync: {window} documents in the last {days} days, {kept} older rows kept, "
              f"{len(columns)} columns written to {final.name}")
        return window + kept
    finally:
        if rows_tmp.exists():
            rows_tmp.unlink()

# ---------------------------------------------------------------- DURATION COUNTER

def fmt_time(seconds):
    seconds = int(round(seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}h {m:02d}m {s:02d}s" if h else f"{m}m {s:02d}s"


# ---------------------------------------------------------------- SYNC BY DATE

def sync_by_date(db, collection, days, field):
    """Like sync, but finds the window with a date field, so _id is not needed."""
    final = csv_file(collection)
    if not final.exists():
        raise RuntimeError("no CSV yet. Run refresh first")
    today = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    cutoff = today - dt.timedelta(days=days)
    cutoff_text = cutoff.isoformat()               # CSV dates are written with isoformat()
    rows_tmp = Path(str(final) + ".rows.tmp")

    window = kept = 0
    try:
        with open(rows_tmp, "w", encoding="utf-8") as out, \
                open(final, newline="", encoding="utf-8-sig") as old:
            reader = csv.DictReader(old)
            columns = dict.fromkeys(reader.fieldnames or [])
            if field not in columns:
                raise RuntimeError(f"the CSV has no '{field}' column, so sync by date cannot be used")
            for doc in read_docs(db[collection], {field: {"$gte": cutoff}}):
                row = flatten(doc)
                for key in row:
                    columns.setdefault(key, None)
                out.write(json.dumps(row, default=str) + "\n")
                window += 1
            for row in reader:
                row.pop(None, None)
                if (row.get(field) or "") < cutoff_text:     # older rows stay as they are
                    out.write(json.dumps(row) + "\n")
                    kept += 1
        write_csv(rows_tmp, columns, final)
        print(f"  sync by {field}: {window} documents in the last {days} days, {kept} older rows kept, "
              f"{len(columns)} columns written to {final.name}")
        return window + kept
    finally:
        if rows_tmp.exists():
            rows_tmp.unlink()
            
# ---------------------------------------------------------------- START HERE
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", nargs="?", default="refresh", choices=["check", "refresh", "sync"])
    ap.add_argument("--only", nargs="*", default=[], help="Power BI query names to process")
    ap.add_argument("--limit", type=int, default=0, help="test (refresh): only this many documents per report")
    ap.add_argument("--days", type=int, default=SYNC_DAYS, help="sync: how many days back to re-read")
    ap.add_argument("--fresh", action="store_true", help="refresh: ignore saved progress and start over")
    ap.add_argument("--main", action= "store_true", help="only the main MIS Report")
    ap.add_argument("--collections", action= "store_true", help="only the other collections (not the main reports)")
    args = ap.parse_args()
    label = "test" if args.limit and args.mode == "refresh" else args.mode
    db = MongoClient(MONGO_URI, serverSelectionTimeoutMS=15000, socketTimeoutMS=120000)[MONGO_DB]

    failed = []
    timings = []
    run_start = time.perf_counter()
    ALL_REPORTS= {**MAIN_REPORTS, **COLLECTIONS}
    if args.only:
        unknown= [n for n in args.only if n not in ALL_REPORTS]
        if unknown:
            sys.exit(f"'Unknown report name(s): {', '.join(unknown)}")
        targets= {n:c for n,c in ALL_REPORTS.items() if n in args.only}
    elif args.main:
        targets= MAIN_REPORTS
    elif args.collections:
        targets= COLLECTIONS
    else:
        targets= ALL_REPORTS
    for name, collection in targets.items():
        print(f"\n{name}")
        if not collection:
            print("  skipped: collection name not set yet")
            continue
        t0 = time.perf_counter()
        rows, status = None, "OK"
        try:
            if args.mode == "check":
                print(f"  {collection}: {db[collection].estimated_document_count()} documents")
            elif args.mode == "sync":
                if name in SYNC_DATE_FIELD:
                    rows = sync_by_date(db, collection, args.days, SYNC_DATE_FIELD[name])
                else:
                    rows = sync(db, collection, args.days)
            else:
                rows = refresh(db, collection, args.limit, args.fresh)
        except Exception as e:
            print(f"  FAILED: {e}")
            failed.append(name)
            status = "FAILED: " + str(e).replace("\n", " ")
        finally:
            took = time.perf_counter() - t0
            timings.append((name, took))
            print(f"  took {fmt_time(took)}")
            if args.mode != "check":
                path = csv_file(collection, test=bool(args.limit) and args.mode == "refresh")
                ok = status == "OK"
                size = f"{path.stat().st_size / 1e6:.1f} MB" if ok and path.exists() else "-"
                (log.info if ok else log.error)(
                    "%s | %s | %s | rows=%s | size=%s | took=%s",
                    label, name, status, rows if ok else "-", size, fmt_time(took))

    total = time.perf_counter() - run_start
    print("\nTime per collection (slowest first):")
    for name, took in sorted(timings, key=lambda x: -x[1]):
        print(f"  {fmt_time(took):>10}  {name}")
    print(f"\nDone in {fmt_time(total)}." + (f" Failed: {', '.join(failed)}" if failed else ""))
    
    if args.mode != "check":
        log.info("%s | RUN COMPLETE | took=%s | failed=%s",
                 label, fmt_time(total), ", ".join(failed) or "none")
    if failed:
        sys.exit(1)
        
main()