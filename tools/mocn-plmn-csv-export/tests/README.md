# Tests and evidence

These are the scripts used to verify the export (see `../VERIFICATION-REPORT.md`). They are not
needed to run the export; keep them for the next time the tool is changed.

They need `psycopg2` and network access to the dev databases, so they run from a developer
machine, not from the export host.

## `build_fixture.py`

Builds a local DuckLake that replicates dev's `gsb_data_kpi_pivot_dev`: the same 6 tables, the same
column names and types, the same `PERIOD_START_TIME` values and the same number of rows per
period, all read from the real dev catalog metadata. Only the KPI values are synthetic. This is
what lets the export be run end to end without the dev server's data mount.

```bash
export DLPW=<ducklake metadata password>
python3 build_fixture.py                 # writes meta.ducklake + ducklake_data/ next to itself
```

Then copy `dev.properties`, point it at the replica and run the export against it:

```properties
ducklake_metadata_target=ducklake:/abs/path/to/meta.ducklake   # replaces the ducklake_metadata_* keys
output_dir=/abs/path/to/out
```

## `independent_check.py`

Checks the exported CSVs without using any of the export script's code: it rebuilds the expected
header from the DuckLake catalog metadata and `KPI_DEFINITION_V2` (read with psycopg2) and compares
the data line count with DuckLake's own file statistics for the same inclusive window.

```bash
export DLPW=<ducklake metadata password>
python3 independent_check.py /abs/path/to/out gsb_data_kpi_pivot_dev \
        "2025-12-20 00:00:00+00" "2026-10-24 15:30:00+00"
```

Exit code 0 = every CSV passed.

## `make_mutants.py`

Writes four defective copies of the export script, each breaking only the CSV that is written
while the validation still reads the true source: dropped rows, a doubled KPI column, lost values,
a wrong column name. Running each one must end with a non-zero exit code - that is the proof the
validation really detects a bad export.

```bash
python3 make_mutants.py ../export_mocn_plmn_csv.py
for m in M1_drop_rows M2_bad_values M3_lost_values M4_bad_header; do
  python3 $m.py /abs/path/to/$m.properties; echo "$m exit=$?"      # each must be non-zero
done
```

## `evidence/`

* `T1_EXPORT_SUMMARY.csv`, `T1_export_run.log.txt` - the full export run of the replica
  (5 tables, 644,612 rows, all validated)
* `PLMN_KPI_COLUMN_MAP.csv` - all 580 `K_<id>` to `KPI_NAME` mappings the export used
