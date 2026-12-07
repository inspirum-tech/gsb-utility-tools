"""
Independent cross-check of an exported CSV, done WITHOUT the export script's own validation.

For each CSV in the output folder:
  * read the header with Python's csv module
  * compare it with the source table's column list (DuckLake catalog metadata, read straight
    from Postgres) and the KPI names (KPI_DEFINITION_V2, read straight from Postgres)
  * confirm:   every non-K_ source column is present, in the same order
               every PLMN K_ column is present under the right KPI_NAME, in source order
               no non-PLMN K_ column leaked in, and no K_ name survived
  * count the data lines and compare with the row count DuckLake's own file statistics give
    for the exported period window
"""
import csv, os, re, sys
from pathlib import Path
import psycopg2

OUT = Path(sys.argv[1])
SCHEMA = sys.argv[2] if len(sys.argv) > 2 else "gsb_data_kpi_pivot_dev"
PST_FROM = sys.argv[3] if len(sys.argv) > 3 else "2025-12-20 00:00:00+00"
PST_TO = sys.argv[4] if len(sys.argv) > 4 else "2026-10-24 15:30:00+00"
K_RE = re.compile(r"^K_(-?\d+)$")

pg = psycopg2.connect(host="192.168.50.218", port=5432, dbname="gsb", user="postgres",
                      connect_timeout=10)
cur = pg.cursor()
cur.execute("""select cast("KPI_ID" as bigint), "KPI_NAME" from gsb_data."KPI_DEFINITION_V2"
               where "KPI_NAME" like '%_PLMN_%' and "APPLICATION" like '%MOCN%'""")
plmn = dict(cur.fetchall())
pg.close()
print(f"KPI_DEFINITION_V2 (direct psycopg2): {len(plmn)} MOCN PLMN KPIs")

dl = psycopg2.connect(host="192.168.50.218", port=5432, dbname="ducklake", user="postgres",
                      password=os.environ["DLPW"], connect_timeout=10)
c = dl.cursor()
c.execute("""
select t.table_name, c.column_name
from metadata.ducklake_schema s
join metadata.ducklake_table t on t.schema_id=s.schema_id and t.end_snapshot is null
join metadata.ducklake_column c on c.table_id=t.table_id and c.end_snapshot is null
where s.end_snapshot is null and s.schema_name=%s
order by t.table_name, c.column_order
""", (SCHEMA,))
src_cols = {}
for tn, cn in c.fetchall():
    src_cols.setdefault(tn, []).append(cn)

c.execute("""
select t.table_name, fcs.min_value, sum(df.record_count)
from metadata.ducklake_schema s
join metadata.ducklake_table t on t.schema_id=s.schema_id and t.end_snapshot is null
join metadata.ducklake_column c2 on c2.table_id=t.table_id and c2.end_snapshot is null
     and c2.column_name='PERIOD_START_TIME'
join metadata.ducklake_data_file df on df.table_id=t.table_id and df.end_snapshot is null
join metadata.ducklake_file_column_stats fcs on fcs.data_file_id=df.data_file_id
     and fcs.column_id=c2.column_id
where s.end_snapshot is null and s.schema_name=%s
group by 1,2
""", (SCHEMA,))
rows_in_window = {}
for tn, pst, n in c.fetchall():
    if PST_FROM <= pst <= PST_TO:                      # the same inclusive window
        rows_in_window[tn] = rows_in_window.get(tn, 0) + int(n)
dl.close()

fails = 0
for csv_path in sorted(OUT.glob("PLMN_*.csv")):
    table = None
    for tn in src_cols:
        if tn in csv_path.name:
            table = tn if (table is None or len(tn) > len(table)) else table
    if table is None:
        print(f"FAIL {csv_path.name}: cannot tell which source table this is")
        fails += 1
        continue

    expected = []
    for cn in src_cols[table]:
        m = K_RE.match(cn)
        if not m:
            expected.append(cn)
    for cn in src_cols[table]:
        m = K_RE.match(cn)
        if m and int(m.group(1)) in plmn:
            expected.append(plmn[int(m.group(1))])

    with open(csv_path, "r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        n_data = sum(1 for _ in reader)

    problems = []
    if header != expected:
        problems.append(f"header differs (csv {len(header)} cols, expected {len(expected)})")
        for i, (a, b) in enumerate(zip(header, expected)):
            if a != b:
                problems.append(f"  first difference at column {i}: csv {a!r} expected {b!r}")
                break
    leaked = [h for h in header if K_RE.match(h)]
    if leaked:
        problems.append(f"K_ column names survived: {leaked[:5]}")
    not_plmn = [h for h in header if h not in expected]
    if not_plmn:
        problems.append(f"columns that should not be there: {not_plmn[:5]}")
    want_rows = rows_in_window.get(table)
    if want_rows is None:
        problems.append("no DuckLake file statistics for this table in the window")
    elif n_data != want_rows:
        problems.append(f"row count: CSV data lines {n_data:,} vs DuckLake statistics {want_rows:,}")

    status = "FAIL" if problems else "PASS"
    fails += bool(problems)
    print(f"{status} {csv_path.name}")
    print(f"     table {table}: {len(header)} columns, {n_data:,} data lines "
          f"(DuckLake statistics {want_rows:,})" if want_rows is not None else "")
    for p in problems:
        print("     " + p)

print(f"\n{'ALL PASS' if fails == 0 else str(fails) + ' FILE(S) FAILED'}")
sys.exit(1 if fails else 0)
