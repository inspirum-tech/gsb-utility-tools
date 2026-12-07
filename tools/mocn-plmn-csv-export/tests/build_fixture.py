"""
Build a local DuckLake that is a faithful replica of dev's gsb_data_kpi_pivot_dev:
same 6 tables, same column names and types (read from the real dev DuckLake metadata),
same PERIOD_START_TIME values and the same row count per period (read from the real
dev file statistics). The K_ values are synthetic.
"""
import os, subprocess, sys, shutil
from pathlib import Path
import psycopg2

HERE = Path(__file__).resolve().parent
DATA = HERE / "ducklake_data"
META = HERE / "meta.ducklake"
SCHEMA = "gsb_data_kpi_pivot_dev"
TYPE_MAP = {"timestamptz": "TIMESTAMPTZ", "int64": "BIGINT", "float64": "DOUBLE", "varchar": "VARCHAR"}

dl = psycopg2.connect(host="192.168.50.218", port=5432, dbname="ducklake", user="postgres",
                      password=os.environ["DLPW"], connect_timeout=10)
c = dl.cursor()
c.execute("""
select t.table_name, c.column_name, c.column_type
from metadata.ducklake_schema s
join metadata.ducklake_table t on t.schema_id=s.schema_id and t.end_snapshot is null
join metadata.ducklake_column c on c.table_id=t.table_id and c.end_snapshot is null
where s.end_snapshot is null and s.schema_name=%s
order by t.table_name, c.column_order
""", (SCHEMA,))
tables = {}
for tn, cn, ct in c.fetchall():
    tables.setdefault(tn, []).append((cn, TYPE_MAP[ct]))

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
group by 1,2 order by 1,2
""", (SCHEMA,))
periods = {}
for tn, pst, n in c.fetchall():
    periods.setdefault(tn, []).append((pst, int(n)))
dl.close()

if DATA.exists():
    shutil.rmtree(DATA)
if META.exists():
    META.unlink()
DATA.mkdir(parents=True)

sql = [f"ATTACH 'ducklake:{META.as_posix()}' AS gsb (DATA_PATH '{DATA.as_posix()}');",
       "SET TimeZone='UTC';",
       f'CREATE SCHEMA IF NOT EXISTS gsb."{SCHEMA}";']
for tn, cols in tables.items():
    coldef = ", ".join(f'"{n}" {t}' for n, t in cols)
    sql.append(f'CREATE TABLE gsb."{SCHEMA}"."{tn}" ({coldef});')
    kcols = [n for n, _ in cols if n.startswith("K_")]
    for pst, n in periods[tn]:
        # keys: SITE_ID/CELL_ID/DEST_SITE_ID/DEST_CELL_ID derived from the row number;
        # values: a deterministic double per (row, column), with ~7% NULLs.
        vals = ", ".join(
            f"CASE WHEN (i*{j + 7}) % 14 = 0 THEN NULL ELSE "
            f"round((i % 997) * {j + 1} * 0.125 + {j}, 6) END" for j, _ in enumerate(kcols))
        sql.append(
            f'INSERT INTO gsb."{SCHEMA}"."{tn}" SELECT '
            f"TIMESTAMPTZ '{pst}', 1000 + i // 97, 20000 + i, 5000 + (i % 13), 60000 + (i % 29), "
            f"TIMESTAMPTZ '{pst}' + INTERVAL 3 MINUTE"
            + (", " + vals if vals else "")
            + f" FROM range({n}) t(i);")
    print(f"{tn}: {len(cols)} columns, {len(periods[tn])} periods, {sum(n for _, n in periods[tn])} rows")

script = HERE / "build.sql"
script.write_text("\n".join(sql), encoding="utf-8")
init = HERE / "empty.sql"
init.write_text("", encoding="utf-8")
with open(script, encoding="utf-8") as fh:
    p = subprocess.run(["duckdb", "-init", str(init), "-batch"], stdin=fh,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
print(p.stdout[-3000:])
sys.exit(p.returncode)
