"""Deletes the *.test.csv files that `main.py refresh --limit N` leaves behind.
Real CSVs (without .test) are never touched.

    python remove_duplicate_csv.py                -> dry run: lists what would be deleted
    python remove_duplicate_csv.py --delete       -> actually deletes
    python remove_duplicate_csv.py --dir "D:\\Work\\PowerBI_project\\data\\csv" --delete
"""
import argparse, os
from pathlib import Path
from dotenv import load_dotenv
from send2trash import send2trash   # put this import at the top of the file

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

ap = argparse.ArgumentParser()
ap.add_argument("--dir", help="csv folder (default: DATA_DIR/csv, same as main.py)")
ap.add_argument("--delete", action="store_true", help="really delete (default is a dry run)")
args = ap.parse_args()

csv_dir = Path(args.dir) if args.dir else Path(os.getenv("DATA_DIR", HERE / "data")) / "csv"
if not csv_dir.is_dir():
    raise SystemExit(f"Folder not found: {csv_dir}")

# Match only names ending exactly in ".test.csv" (plus leftover progress files of test runs).
patterns = ["*.test.csv", "*.test.csv.rows.tmp", "*.test.csv.state", "*.test.csv.tmp"]
files = sorted({p for pat in patterns for p in csv_dir.glob(pat)})

if not files:
    raise SystemExit(f"No test files in {csv_dir}")

total = 0
for p in files:
    size = p.stat().st_size
    total += size
    print(("DELETE  " if args.delete else "would delete  ") + f"{p.name}  ({size / 1024:.0f} KB)")
    if args.delete:
        send2trash(str(p))

print(f"\n{len(files)} file(s), {total / 1024:.0f} KB " + ("deleted." if args.delete else "found. Run again with --delete to remove them."))