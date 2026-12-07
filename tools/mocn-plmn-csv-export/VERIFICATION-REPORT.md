# MOCN PLMN KPI CSV export - verification report

Date: 2026-12-07. Tool: `tools/mocn-plmn-csv-export`.
Verified by running the script and by cross-checking its output against the databases directly
(psycopg2, not the script's own code path).

## 1. Verdict

The export is correct and safe to share for the dev `gsb_data_kpi_pivot_dev` tables, with one
limitation: the final run on the real dev DuckLake **data files** has not been done, because the
DuckLake data path is only mounted on the dev server and no SSH access to it was available from
this machine. Everything that does not need those files was verified against the real dev
databases; everything that does was verified on a local DuckLake replica of the same tables.

What this means in practice: the KPI resolution, the table discovery, the column selection, the
renaming and the resource behaviour are verified against dev's own catalog and definitions. The
`COPY` that reads the parquet files is the one step exercised only on the replica.

## 2. What was checked against the real dev environment

Source of truth read directly: Postgres `gsb` (192.168.50.218) and the DuckLake catalog metadata
database `ducklake` on the same host.

| Check | Result |
|---|---|
| `gsb_data.KPI_DEFINITION_V2` reachable, 22 columns, 7,403 rows | yes |
| MOCN PLMN KPIs: `KPI_NAME LIKE '%_PLMN_%' AND APPLICATION LIKE '%MOCN%'` | **580** rows |
| `KPI_ID` unique among those 580, `KPI_NAME` unique among those 580 | yes, 580 / 580 |
| `KPI_ID` range | 602189 .. 602768 |
| Families (APPLICATION, TIME_AGGREGATE, NETWORK_LEVEL, TECHNOLOGY, VENDOR) | 5, all `MOCN / Q / CELL` |
| MOCN/Q/CELL/5G/ERS | 132 KPIs |
| MOCN/Q/CELL/5G/NSN | 116 KPIs |
| MOCN/Q/CELL/LTE/ERS | 100 KPIs |
| MOCN/Q/CELL/LTE/HW | 152 KPIs |
| MOCN/Q/CELL/LTE/NSN | 80 KPIs |
| Derived table names all present in `gsb.gsb_data_kpi_pivot_dev` | 5 of 5 |
| Every one of the 580 KPI ids has a `K_<id>` column in its family's table | yes, 0 missing |
| `--dry-run` against the real dev catalog and the real definitions | exit 0, 5/5 tables, column counts identical to the catalog metadata |

Why the APPLICATION filter matters: `KPI_NAME LIKE '%_PLMN_%'` alone returns **656** rows on dev.
The extra 76 are `ENIQS_CAT6` ERS/LTE KPIs whose names contain `PLMN0` / `PLMN1`
(e.g. `FDD_ERAB_SR_%_PLMN0_Optus_DEN_ENIQS`). `APPLICATION LIKE '%MOCN%'` removes exactly those 76
and leaves the 580 MOCN PLMN KPIs. Both patterns are configurable.

### Column split per table (real dev catalog)

| Table | Columns | Kept as they are | PLMN KPI columns | Non-PLMN `K_` columns left out |
|---|---|---|---|---|
| KPI_MOCN_QRLY_CELL_5G_ERS_NEW_P | 200 | 6 | 132 | 62 |
| KPI_MOCN_QRLY_CELL_5G_NSN_NEW_P | 122 | 6 | 116 | 0 |
| KPI_MOCN_QRLY_CELL_LTE_ERS_NEW_P | 205 | 6 | 100 | 99 |
| KPI_MOCN_QRLY_CELL_LTE_HW_NEW_P | 158 | 6 | 152 | 0 |
| KPI_MOCN_QRLY_CELL_LTE_NSN_NEW_P | 86 | 6 | 80 | 0 |

The 6 columns kept unchanged are `PERIOD_START_TIME, SITE_ID, CELL_ID, DEST_SITE_ID,
DEST_CELL_ID, UPDATE_TIMESTAMP` - the whole non-KPI column list of these tables. Nothing else
exists to drop.

`KPI_MOCN_QRLY_CELL_NB-IOT_ERS_NEW_P` is the sixth table in that schema and is **not** exported:
`KPI_DEFINITION_V2` has no MOCN PLMN KPI for ERS/NB-IOT, so that table holds no PLMN column. The
script never looks for it, because discovery starts from the definitions.

## 3. Test environment for the data path

A local DuckLake was built as a replica of `gsb_data_kpi_pivot_dev`: the same 6 tables, the same
column names and types (read from the real dev catalog metadata), the same `PERIOD_START_TIME`
values and the same number of rows per period (read from dev's own DuckLake file statistics).
Only the KPI values are synthetic. Totals: 675,947 rows over the 6 tables, 644,612 of them in the
5 exported tables.

The KPI definitions in every run below come from the **real** dev `KPI_DEFINITION_V2`.

## 4. Test results

| # | Test | Expected | Result |
|---|---|---|---|
| T1 | Full export, all 3 vendors, whole dev window | 5 CSVs, all validated, exit 0 | exit 0; 5/5 tables; 644,612 rows; 0 warnings, 0 errors; 16s |
| T2 | Independent cross-check of every CSV (not the script's own validation) | headers and row counts match the catalog and the definitions | ALL PASS, see below |
| T3 | `from = to = 2026-09-17 11:45:00` (HW) | 6 rows (that period's count in dev's statistics) | 6 rows |
| T4 | `from = 11:45:00`, `to = 12:00:00` (HW) | 12 rows = 6 + 6, i.e. the end period **is** included | 12 rows |
| T5 | `from = 11:45:00`, `to = 11:59:59` (HW) | 6 rows, the 12:00 period excluded | 6 rows |
| T6 | `--dry-run` | no CSV written, 5 `DRY_RUN` lines, exit 0 | as expected |
| T7 | `additional_context=V2` on dev (wrong value) | all 5 reported `MISSING_TABLE`, non-zero exit | exit 2, 5x MISSING_TABLE; names rendered `KPI_MOCN_QRLY_CELL_LTE_ERS_V2_P` etc. |
| T8 | `duckdb_memory_limit=256MB`, `duckdb_threads=1`, the two big ERS tables | completes and validates | exit 0, 617,774 rows, 16s |
| T9 | `csv_order_by=PERIOD_START_TIME,SITE_ID,CELL_ID` | sorted CSV, still validated | exit 0, rows sorted |
| T10 | `validation=counts` | row count + header + non-NULL counts only | exit 0, log says so |
| T11 | `additional_context=` (empty) | token and its underscore disappear | `KPI_MOCN_QRLY_CELL_LTE_ERS_P` |

### T2 - independent cross-check

Done by a separate script that reads Postgres directly with psycopg2 and never uses the export
script's code. For each CSV it rebuilds the expected header from (a) the source table's column
list in the DuckLake catalog metadata and (b) the `KPI_NAME` of each PLMN `K_` column in
`KPI_DEFINITION_V2`, then compares it to the real header, and compares the number of data lines
with the row count DuckLake's own file statistics give for the same inclusive window.

```
PASS PLMN_ERS_KPI_MOCN_QRLY_CELL_5G_ERS_NEW_P_...csv    138 columns, 286,959 lines (statistics 286,959)
PASS PLMN_ERS_KPI_MOCN_QRLY_CELL_LTE_ERS_NEW_P_...csv   106 columns, 330,815 lines (statistics 330,815)
PASS PLMN_HW_KPI_MOCN_QRLY_CELL_LTE_HW_NEW_P_...csv     158 columns,  17,798 lines (statistics  17,798)
PASS PLMN_NSN_KPI_MOCN_QRLY_CELL_5G_NSN_NEW_P_...csv    122 columns,   4,520 lines (statistics   4,520)
PASS PLMN_NSN_KPI_MOCN_QRLY_CELL_LTE_NSN_NEW_P_...csv    86 columns,   4,520 lines (statistics   4,520)
ALL PASS
```

It also confirmed, per file: no `K_<id>` name survived in the header, no column is present that
should not be, the non-KPI columns come first in the table's own order, and the PLMN columns
follow in the source column order.

## 5. Proof that the validation is not a no-op

Four defects were injected into copies of the script, one at a time, so that only the written CSV
is wrong while the validation query still reads the true source. Every one was caught, with a
non-zero exit code.

| Injected defect | Detected as |
|---|---|
| `LIMIT 5` added to the `COPY` (rows silently dropped) | `row count: source 17,798 vs CSV 5`, exit 2 |
| one KPI column written doubled | `SUM source 145175412.0 vs CSV 290350824.0`, exit 2 |
| half of one KPI column written as NULL | `non-NULL count source 15,254 vs CSV 7,584` and the SUM, exit 2 |
| one column written under the name `WRONG_NAME` | `FAILED_HEADER ... only in CSV ['WRONG_NAME'], missing [...]`, exit 2 |

## 6. Mapping spot check

From `_PLMN_KPI_COLUMN_MAP.csv` for `KPI_MOCN_QRLY_CELL_LTE_NSN_NEW_P`:

```
K_602573 -> NSN_LTE_QRLY_PLMN_MBPS_Average_DL_User_Throughput_OPTUS_NUM
K_602574 -> NSN_LTE_QRLY_PLMN_MBPS_Average_DL_User_Throughput_OPTUS_DEN
```

602573 is the lowest NSN/LTE PLMN `KPI_ID` in `KPI_DEFINITION_V2`, and those are its stored names.

First rows of that CSV, showing UTC timestamps and NULL written as an empty field:

```
PERIOD_START_TIME,SITE_ID,CELL_ID,DEST_SITE_ID,DEST_CELL_ID,UPDATE_TIMESTAMP,NSN_LTE_QRLY_PLMN_...NUM,...DEN
2026-09-15 00:30:00+00,1000,20000,5000,60000,2026-09-15 00:33:00+00,,
2026-09-15 00:30:00+00,1000,20001,5001,60001,2026-09-15 00:33:00+00,0.125,1.25
```

The session runs with `SET TimeZone='UTC'`, so every timestamp is written with the `+00` offset.

## 7. Resources and timing

Measured on the replica (laptop, DuckDB CLI v2.0.1), whole dev window, 644,612 rows, 517 MiB of
CSV:

* default settings (`threads=2`, `memory_limit=2GB`): **16 s**, 7 DuckDB calls
* `threads=1`, `memory_limit=256MB`, the two largest tables (617,774 rows): **16 s**, completed and
  validated - the export streams and never needs the table in memory

The script holds nothing but column names in Python: `COPY ... TO` streams the rows, and the
validation is two aggregate scans (one over the source, one over the CSV) that return a single row
each. The PERIOD_START_TIME and KPI column filters are both applied inside the SQL, never in
Python.

Two changes made during verification because the first version was slow:

* the `KPI_DEFINITION_V2` read is pushed down to Postgres with `postgres_query()` instead of being
  scanned through the attached catalog: **70 s -> ~2 s**
* `COPY` and the validation query now run in one DuckDB call, and the Postgres catalog is attached
  only for the one call that needs it: 18 DuckDB calls -> **7**, whole run 2 m 34 s -> **16 s**

Note on the 110 s dry run against the real dev catalog: that is the laptop-to-dev network, not the
script. On the dev server both databases are local.

## 8. Limitations and what is still open

1. **Not run on the real dev data files.** The DuckLake data path `/mnt/mfs/gsb_data/duckdb/ducklake`
   is only mounted on the dev server, and the SSH key available here was refused
   (`Permission denied (publickey)`). The real-data run is the one step left; it is the same
   command as T1 with `dev.properties`.
2. **UAT and PROD settings are unverified.** Neither `10.201.170.205` nor `172.24.9.234` is
   reachable from this machine (TCP 5432 times out). The values in `uat.properties` and
   `prod.properties` were taken from the deployed data-transformer and kpi-calculation overlays
   (catalog name, metadata host, pivot schema `gsb_data_kpi_pivot`, `additional_context=V2`).
   In `prod.properties`, `kpidef_host` and `kpidef_user` are still `REPLACE_WITH_...`: the `gsb`
   Postgres that holds `KPI_DEFINITION_V2` in prod is not recorded in any repo config.
   Also: whether UAT/PROD hold MOCN PLMN KPI rows in `KPI_DEFINITION_V2` at all was not checked.
   Run `--dry-run` there first.
3. **Dev's live transformer config differs from the repo.** The repo's dev overlay says
   `schema = gsb_data_kpi_pivot_dev_V2` and `additional_context = "NEW"`, but the catalog shows the
   MOCN tables in `gsb_data_kpi_pivot_dev`. `dev.properties` follows the catalog
   (`pivot_schema=gsb_data_kpi_pivot_dev`, `additional_context=NEW`), as confirmed for this export.
4. **Empty strings in VARCHAR columns.** These tables have no VARCHAR column today. If one is ever
   added, CSV cannot tell an empty string from NULL, so the non-NULL count check would treat both
   the same. The row count, header and numeric checks are unaffected.
