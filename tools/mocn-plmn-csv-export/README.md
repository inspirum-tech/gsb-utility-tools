# MOCN PLMN KPI CSV export

Exports the MOCN PLMN KPI data from the DuckLake pivot tables into CSV files, one CSV per pivot
table, with the `K_<KPI_ID>` columns replaced by the KPI names from `KPI_DEFINITION_V2`.

One Python file, one property file per environment. No pip install, no internet access needed.

---

## 1. What you get

For every MOCN PLMN pivot table of the selected vendors, one CSV holding:

* every non-KPI column of the table, unchanged and in the table's own order
  (`PERIOD_START_TIME`, `SITE_ID`, `CELL_ID`, `DEST_SITE_ID`, `DEST_CELL_ID`, `UPDATE_TIMESTAMP`)
* only the `K_<KPI_ID>` columns whose KPI is a MOCN PLMN KPI, each renamed to its `KPI_NAME`
* every row whose `PERIOD_START_TIME` is inside the configured window (both ends included)

Plus, in the same output folder:

| File | What it is |
|---|---|
| `_EXPORT_SUMMARY.csv` | one line per table: status, source row count, CSV row count, column counts |
| `_PLMN_KPI_COLUMN_MAP.csv` | which `K_<id>` column became which CSV column, per table |
| `export_run.log` | the full run log (appended to on every run) |

## 2. Before you start

On the server you run this on:

* `python3` (3.8 or newer, standard library only)
* the `duckdb` CLI on the `PATH`
* the `ducklake` and `postgres` DuckDB extensions **already installed**
  (`~/.duckdb/extensions`). The script only does `LOAD`, never `INSTALL`, so it works without
  internet access. Check with:

  ```bash
  duckdb -c "LOAD ducklake; LOAD postgres; SELECT 'extensions ok';"
  ```

* the DuckLake **data path** of that environment mounted locally
  (dev `/mnt/mfs/gsb_data/duckdb/ducklake`, uat `/apps/moosefs/mount/gsb_data/ducklake`,
  prod `/apps/moosefs/mount/gsb_data/gsb_kpi_api`). This is why the export has to run on a
  server of that environment, not on a laptop.
* network access to the two Postgres databases of that environment (the DuckLake catalog
  metadata, and `gsb` which holds `KPI_DEFINITION_V2`).

## 3. Steps

### Step 1 — pick the property file

```
dev.properties    uat.properties    prod.properties
```

`uat.properties` and `prod.properties` carry the values from the deployed data-transformer and
kpi-calculation overlays. In `prod.properties`, `kpidef_host` and `kpidef_user` are still
`REPLACE_WITH_...`: set them to the `gsb` Postgres that holds `KPI_DEFINITION_V2` before the run.

### Step 2 — set the period window

Both ends are **inclusive** and in **UTC**. A row is exported when
`PERIOD_START_TIME >= from` **and** `PERIOD_START_TIME <= to`.

```properties
period_start_time_from=2025-12-20 00:00:00
period_start_time_to=2026-10-24 15:30:00
```

The format is `YYYY-MM-DD HH:MM:SS`; the script refuses anything else.
To export one 15-minute period, put the same value in both.

### Step 3 — choose the vendors

```properties
vendors=ERS,HW,NSN      # any one or more of ERS, HW, NSN
```

Only the KPI families of these vendors are exported. A family of another vendor is listed in the
log as "vendor not selected" and skipped.

### Step 4 — set the output folder

```properties
output_dir=./out/dev
```

Created if missing. Everything in section 1 is written there. Make sure there is room: the CSVs
are plain text, roughly 0.9 KB per row per 138 columns (dev's full window is about 0.5 GB).

### Step 5 — give the passwords

Keep passwords out of the property files: name the environment variables instead (that is what
`*_password_env` is for) and export them for the run.

```bash
export DUCKLAKE_PG_PASSWORD='<the ducklake metadata password>'
export GSB_PG_PASSWORD='<the gsb postgres password>'
```

If a database uses trust/peer authentication for your user, leave the variable unset.

### Step 6 — dry run (optional but recommended)

Resolves the KPIs and the table names, checks the tables exist, writes no CSV:

```bash
python3 export_mocn_plmn_csv.py dev.properties --dry-run
```

### Step 7 — run

```bash
python3 export_mocn_plmn_csv.py dev.properties
```

### Step 8 — check the result

* exit code `0` and the last log line `RESULT: SUCCESS` means every table was exported **and**
  validated against its source.
* a non-zero exit code means at least one problem; the log lines starting `ERROR` and the
  `status` column of `_EXPORT_SUMMARY.csv` say which table and what.

```bash
echo $?                       # 0 = success
cat out/dev/_EXPORT_SUMMARY.csv
```

## 4. What the script checks for you

After each CSV is written, it is read back and compared with the source query:

1. **Row count** — rows in the CSV == rows in the source for the same window.
2. **Header** — the CSV header is exactly the expected column list, in order, no duplicates.
3. **Per-column non-NULL count** — for every exported column.
4. **Per-column SUM** — for every numeric column (`validation=full`).

Any mismatch is logged as `ERROR`, marks the table `FAILED_VALIDATION` in the summary, and makes
the run exit non-zero. Set `validation=counts` to skip step 4 on a very large window, or
`validation=off` to skip the check altogether (not recommended).

It also refuses to start, or fails the run, when:

* two KPI definitions share a `KPI_ID` or a `KPI_NAME` (the CSV header would be ambiguous)
* a renamed KPI column would collide with a column kept as it is
* a family's pivot table is not in the catalog (`fail_on_missing_table=true`)
* the period window is malformed or inverted

A PLMN KPI with no column in its pivot table (nothing was ever calculated for it) is reported as a
warning; set `fail_on_missing_kpi_column=true` to make it fail the run instead.

## 5. Which KPIs are exported

`KPI_DEFINITION_V2` is the source of truth. A KPI is a MOCN PLMN KPI when **both** match:

```properties
kpi_name_pattern=%_PLMN_%
application_pattern=%MOCN%
```

The `APPLICATION` pattern matters: without it, the legacy `ENIQS_CAT6` KPIs whose names contain
`PLMN0` / `PLMN1` would be picked up too.

The table name of each family is built the same way the data-transformer builds it:

```
KPI_{APPLICATION}_{TIME_RESOLUTION}_{NETWORK_LEVEL}_{TECHNOLOGY}_{VENDOR}_{ADDITIONAL_CONTEXT}_P
```

with `TIME_AGGREGATE` `Q` → `QRLY` and `additional_context` `NEW` on dev, `V2` on uat/prod — the
value of `additional_context` in that environment's transformer config. On dev this gives
`KPI_MOCN_QRLY_CELL_5G_ERS_NEW_P` and its four siblings in `gsb_data_kpi_pivot_dev`.

## 6. Resources

The export streams: DuckDB's `COPY ... TO` writes the CSV row by row and the script never holds a
table in Python. The defaults are deliberately small:

```properties
duckdb_threads=2
duckdb_memory_limit=2GB
duckdb_temp_directory=/tmp/mocn-plmn-export-tmp     # spill folder, needs free disk
csv_order_by=                                       # empty = no sort (lowest memory)
```

Filling in `csv_order_by` (for example `PERIOD_START_TIME,SITE_ID,CELL_ID`) sorts each CSV, which
costs memory or spill space on a large window. Leave it empty unless the recipients need the rows
in a particular order.

## 7. Common problems

| Symptom | Cause / fix |
|---|---|
| `Extension "ducklake" not found` | the extensions are not in `~/.duckdb/extensions` on that host. Find the shared folder (`ls /apps/moosefs/mount/software/duckdb/extension`) and set `duckdb_extension_directory` to it |
| the run prints the output directory and then hangs | `duckdb_cli` points at a wrapper script. UAT's `run.sh` ignores its arguments and opens an interactive shell. Point `duckdb_cli` at the duckdb **binary** instead |
| the run hangs before `duckdb CLI:` appears | `duckdb_temp_directory` is on a network path or one you cannot create. Put it on local disk (`/tmp/...`) or leave it empty |
| `DATA_PATH parameter ... does not match existing data path` | `ducklake_data_path` is set and differs from the catalog's own value — leave it empty |
| `no rows came back from KPI_DEFINITION_V2` | wrong `kpidef_*` connection, schema or table |
| `MISSING_TABLE` | the family's pivot table does not exist in `pivot_schema`: check `additional_context` and `pivot_schema` against that environment's transformer config |
| `fe_sendauth: no password supplied` | export the password environment variable (step 5) |
| 0 rows exported | the period window is outside the data; check the window against the table |
