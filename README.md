# MongoDB → CSV Export Pipeline for Power BI

A command-line tool that reads collections from a MongoDB database and writes one flat CSV file per collection, so Power BI (or any BI tool) can load them with Power Query. It is built to run unattended on a schedule: long exports can resume after a failure, and a CSV is replaced only when it is complete.

> **Data note:** this repository contains code only. No company data, credentials, collection names or dashboards are included. All connection details and collection names are supplied through local, git-ignored configuration files.

---

## Why this exists

BI tools work well with flat files but not with nested documents. This tool:

1. Pulls documents from MongoDB with a read-only account.
2. Flattens nested documents into columns (`category.name`) and serialises lists.
3. Writes a clean CSV that Power BI refreshes from.

## How it works

```
MongoDB  ──►  read in _id order, 100,000 docs per query
                 │   (retry with backoff on dropped connections)
                 ▼
          flatten each document  ──►  rows.tmp  (+ state file with last _id)
                 │
                 ▼
          write CSV with the complete header  ──►  atomic swap into place
                 │
                 ▼
          Power BI / Power Query reads the CSV
```

**Two-pass write.** Documents in a collection do not all have the same fields, so the first pass reads and flattens every document while collecting the full set of columns. The second pass writes the CSV with the complete header. Memory use stays flat because rows are streamed through a temporary file and not held in a list.

**Atomic replace.** The CSV is built as a temporary file and swapped in with `os.replace()` only when finished, so Power BI never reads a half-written file.

**Resumable refresh.** Progress (last `_id`, byte offset, row count, columns seen) is checkpointed every batch. If a run is stopped or crashes, the next `refresh` continues from the last checkpoint. An unfinished refresh older than 12 hours is discarded and restarted.

**Connection retries.** Dropped connections and expired cursors are retried with exponential backoff (up to 8 times), continuing after the last document read, so nothing is read twice or skipped.

## Features

- Full `refresh` and incremental `sync` modes
- Resume after interruption, with `--fresh` to force a restart
- Per-collection timing, a slowest-first summary, and a log file
- `check` mode to test the connection and show document counts
- `--limit N` for quick test runs that write to separate `.test.csv` files
- Run everything, only the main reports (`--main`), only the other collections (`--collections`), or named reports (`--only`)

## Requirements

- Python 3.10+
- Network access to the MongoDB server
- A **read-only** MongoDB user (the tool never writes to the database)

```bash
pip install -r requirements.txt   # pymongo, python-dotenv
```

## Configuration

Copy `.env.example` to `.env` and fill it in. **Never commit `.env`.**

| Variable    | Required | Description                                                                 |
| ----------- | -------- | --------------------------------------------------------------------------- |
| `MONGO_URI` | Yes      | Connection string. Add `directConnection=true` if replica-set hostnames are not resolvable from your machine |
| `MONGO_DB`  | Yes      | Database name                                                               |
| `BRANCH`    | Yes      | Label used in output file names                                             |
| `DATA_DIR`  | No       | Output folder (default: `data/` next to the script)                         |

### Collection names

The mapping from report name to MongoDB collection name is kept out of the code, in a JSON file that is **git-ignored** because the real names are internal. By default the tool reads `collection_names.json` next to `main.py`. Set `COLLECTION_NAMES` in `.env` to use another path.

Copy `collection_names.example.json`, rename the copy to `collection_names.json`, and replace the sample entries:

```json
{
  "main_reports": {
    "ReportA": "collection_a",
    "ReportB": "collection_b"
  },
  "collections": {
    "TableC": "collection_c",
    "TableD": "collection_d"
  }
}
```

- The key (`ReportA`) is the Power BI query name and the value is the MongoDB collection name. The CSV is named after the collection.
- `main_reports` are your core reports and `collections` are everything else. `--main` and `--collections` select between them.
- If the file is missing, the tool exits with a message telling you to create it.

## Usage

```bash
python main.py                         # same as refresh, all reports
python main.py check                   # test connection, show document counts
python main.py refresh                 # read every document, rewrite the CSVs
python main.py refresh --fresh         # ignore saved progress and start over
python main.py sync                    # re-read the last 60 days and merge
python main.py sync --days 30          # re-read the last 30 days
python main.py refresh --main          # only the main reports
python main.py refresh --collections   # only the other collections
python main.py refresh --only ReportA ReportB
python main.py refresh --limit 500     # test: first 500 docs, writes *.test.csv
```

## Incremental sync and its limits

`sync` re-reads documents from a recent window and merges them with the existing CSV, so daily runs are fast. The window is found in one of two ways:

- **By `_id` timestamp** (default): the creation time embedded in the ObjectId.
- **By a date field**: for collections listed in `SYNC_DATE_FIELD`.

**Known limitation:** syncing by `_id` only picks up documents *created* inside the window. A document edited in place after that window keeps its old values in the CSV until the next full `refresh`. If your reports depend on fields that change after creation (status, amounts), schedule a periodic full `refresh` as well.

## Scheduling

The tool does not schedule itself. Run it from your operating system's scheduler, for example Windows Task Scheduler or cron, with a command such as `python main.py sync`. A typical setup is a daily `sync` and a weekly `refresh`.

## Using the output in Power BI

1. In Power BI Desktop, choose **Get Data → Text/CSV** (or **Folder** to load many files).
2. Point it at the `csv/` folder under `DATA_DIR`.
3. Clean and type the columns in Power Query, then build your report.
4. Refresh the report after each scheduled export.

## Project structure

```
.
├── main.py                          # export logic and command-line interface
├── requirements.txt                 # Python dependencies
├── .env.example                     # template for configuration (no secrets)
├── collection_names.example.json    # template for the report-to-collection mapping
├── collection_names.json            # your real mapping (git-ignored)
└── data/                            # output (git-ignored)
    ├── csv/                         # CSV files read by Power BI
    └── refresh.log                  # run log
```

<!-- TODO: if you keep helper scripts in the repo (check_privileges.py, daily.bat,
     remove_duplicate_csv.py, reading_csv.ipynb), add one line for each here,
     or remove the ones you don't use before publishing. -->

## Security

- Credentials live only in `.env`, which is git-ignored.
- Real collection names live only in `collection_names.json`, which is git-ignored.
- Use a MongoDB account with read-only permissions.
- Exported CSVs may contain sensitive business data. Keep `data/` out of version control and do not publish reports built from it to the public web.

## Roadmap

- [ ] Sync on an `updated_at` field so edited documents are picked up
- [ ] Add the `if __name__ == "__main__":` guard so the module can be imported
- [ ] Unit tests for `flatten()` and the resume logic
- [ ] Optional Parquet output for faster BI loads

## License

Add a license of your choice.