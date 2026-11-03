"""
Reads the portal's MongoDB directly (no API) and writes one CSV per collection for Power BI.
There are no other saved files: the CSV itself is the saved data. Each CSV is built in a
temporary file and swapped in only when it is complete, so Power BI never sees a half-written file.

    python main.py                          -> same as "refresh"
    python main.py check                    -> test the connection, show document counts
    python main.py refresh                  -> read every document and rewrite the CSV
    python main.py sync                     -> re-read only the last 60 days and merge them into the existing CSV
    python main.py sync --days 30           -> same, but only the last 30 days
    python main.py refresh --only DataOutInvoiceCollection   -> only the named reports
    python main.py refresh --limit 500      -> test: first 500 documents per report, written to <name>.test.csv

Needed in .env:
    MONGO_URI=mongodb://user:password@host:27017/?authSource=admin
    MONGO_DB=your_database_name
    BRANCH=ITC02                                   (used in the file names)
Optional in .env:
    DATA_DIR=D:\\Work\\PowerBI_project\\data         (default: data next to this file)

Install:  pip install pymongo python-dotenv
"""
import os, sys, csv, json, time, argparse, datetime as dt
from pathlib import Path
from dotenv import load_dotenv
from pymongo import MongoClient
from bson import ObjectId
from bson.decimal128 import Decimal128

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")
csv.field_size_limit(2**31 - 1)   # some columns hold long JSON text; the default limit is too small

# ---------------------------------------------------------------- SETTINGS
MONGO_URI = os.environ["MONGO_URI"]
MONGO_DB = os.environ["MONGO_DB"]
BRANCH = os.environ["BRANCH"]
SYNC_DAYS = 60   # sync re-reads documents created in the last 60 days

DATA_DIR = Path(os.getenv("DATA_DIR", HERE / "data"))
CSV_DIR = DATA_DIR / "csv"   # CSV files that Power BI reads
CSV_DIR.mkdir(parents=True, exist_ok=True)

# Power BI query name -> MongoDB collection name (the CSV is named after the collection).
COLLECTIONS = {
    "ApplicationUserCollection": "elabs-prod.itclabs_prod_application_user_collection",
    "CustomerContactCollection": "elabs-prod.itclabs_prod_customer_contact_collection",
    "CustomerMasterCollection": "elabs-prod.itclabs_prod_customer_master_collection",
    "DataOutAccountSalesCollecion": "elabs-prod.itclabs_prod_data_out_account_sales_collection",
    "DataOutInvoiceCollection": "elabs-prod.itclabs_prod_data_out_invoice_collection",
    "DataOutInvoicedOrder": "elabs-prod.itclabs_prod_data_out_invoiced_order",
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


# ---------------------------------------------------------------- REFRESH
def refresh(db, collection, limit):
    """Read every document and rewrite the CSV."""
    final = csv_file(collection, test=bool(limit))
    rows_tmp = Path(str(final) + ".rows.tmp")      # flattened rows, one JSON object per line

    cursor = db[collection].find({})
    if limit:
        cursor = cursor.limit(limit)

    columns, count = {}, 0                         # a dict keeps the columns in first-seen order
    try:
        # Pass 1: read every document once, flatten it, and note every column that appears.
        # The header must list all columns, so rows go to a temporary file instead of memory.
        with open(rows_tmp, "w", encoding="utf-8") as f:
            for doc in cursor:
                row = flatten(doc)
                for key in row:
                    columns.setdefault(key, None)
                f.write(json.dumps(row, default=str) + "\n")
                count += 1
                if count % 100000 == 0:
                    print(f"  {count} documents read")
        if count == 0:
            print("  nothing to export (no documents), existing CSV left as it is")
            return
        write_csv(rows_tmp, columns, final)
        print(f"  refreshed. {count} rows, {len(columns)} columns written to {final.name}")
    finally:
        if rows_tmp.exists():
            rows_tmp.unlink()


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
            for doc in db[collection].find({"_id": {"$gte": since}}):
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
    args = ap.parse_args()

    db = MongoClient(MONGO_URI, serverSelectionTimeoutMS=15000)[MONGO_DB]

    failed = []
    for name, collection in COLLECTIONS.items():
        if args.only and name not in args.only:
            continue
        print(f"\n{name}")
        if not collection:
            print("  skipped: collection name not set yet")
            continue
        try:
            if args.mode == "check":
                print(f"  {collection}: {db[collection].estimated_document_count()} documents")
            elif args.mode == "sync":
                sync(db, collection, args.days)
            else:
                refresh(db, collection, args.limit)
        except Exception as e:                       # one broken report must not stop the others
            print(f"  FAILED: {e}")
            failed.append(name)

    print("\nDone." + (f" Failed: {', '.join(failed)}" if failed else ""))
    if failed:
        sys.exit(1)


main()