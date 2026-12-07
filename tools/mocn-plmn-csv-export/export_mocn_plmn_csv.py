#!/usr/bin/env python3
"""
Export the MOCN PLMN KPI data from the DuckLake pivot tables into CSV files.

What it does, in order:

  1. Reads the MOCN PLMN KPI definitions from Postgres (KPI_DEFINITION_V2): the rows whose
     KPI_NAME matches the PLMN pattern AND whose APPLICATION matches the MOCN pattern.
  2. Groups them into families (APPLICATION, TIME_RESOLUTION, NETWORK_LEVEL, TECHNOLOGY, VENDOR)
     and builds each family's DuckLake pivot table name from the configured naming template
     (the same rule the data-transformer uses).
  3. Keeps the families of the configured vendors and checks each table exists in the catalog.
  4. For every table, writes ONE CSV holding
         - every non-KPI column of the table, unchanged and in the table's own order
         - only the K_<KPI_ID> columns whose id is a MOCN PLMN KPI, renamed to the KPI_NAME
       for the rows inside the PERIOD_START_TIME window (both ends inclusive, UTC).
  5. Validates each CSV against its source: row count, header, per-column non-NULL count and
     per-column SUM of every numeric column. Any mismatch fails the run.

Everything runs inside the DuckDB CLI: it reads Postgres (postgres extension) and the DuckLake
catalog (ducklake extension) and streams the CSV out with COPY, so no table is ever held in
Python memory. Only the Python standard library is used.

Usage:
    python3 export_mocn_plmn_csv.py dev.properties
    python3 export_mocn_plmn_csv.py dev.properties --dry-run     # discover + report, write nothing

Exit code 0 = every table exported and validated. Non-zero = at least one problem (the log and
the summary CSV say which).
"""
import argparse
import csv
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

KPI_COL_RE_TEMPLATE = r"^{prefix}(-?\d+)$"
# Variables that make some DuckDB CLI builds print an agent-friendly format instead of plain CSV.
AGENT_ENV_VARS = ("AI_AGENT", "CLAUDECODE", "CLAUDE_CODE")
TS_FMT = "%Y-%m-%d %H:%M:%S"
DEF_FIELDS = ("KPI_ID", "KPI_NAME", "APPLICATION", "TIME_RESOLUTION",
              "NETWORK_LEVEL", "TECHNOLOGY", "VENDOR")

# DuckLake / DuckDB column type -> the type used when the CSV is read back for validation.
TYPE_MAP = {
    "timestamptz": "TIMESTAMPTZ",
    "timestamp with time zone": "TIMESTAMPTZ",
    "timestamp": "TIMESTAMP",
    "int32": "INTEGER",
    "int64": "BIGINT",
    "float32": "FLOAT",
    "float64": "DOUBLE",
    "double": "DOUBLE",
    "varchar": "VARCHAR",
}
NUMERIC_TYPES = {"INTEGER", "BIGINT", "FLOAT", "DOUBLE", "HUGEINT", "SMALLINT", "TINYINT"}
EXACT_SUM_TYPES = {"INTEGER", "BIGINT", "HUGEINT", "SMALLINT", "TINYINT"}


# --------------------------------------------------------------------------------------- config

def load_properties(path):
    """key=value, '#' comment lines, inline ' #' comments stripped. Same format as the other tools."""
    props = {}
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("!"):
                continue
            if "=" not in s:
                raise SystemExit(f"{path}:{lineno}: not a key=value line: {s}")
            k, v = s.split("=", 1)
            v = v.strip()
            if " #" in v:
                v = v.split(" #", 1)[0].rstrip()
            props[k.strip()] = v
    return props


class Config:
    def __init__(self, props, path):
        self.props = props
        self.path = path

    def get(self, key, default=None, required=False):
        v = self.props.get(key, default)
        if required and (v is None or v == ""):
            raise SystemExit(f"{self.path}: required setting '{key}' is missing or empty")
        return v

    def get_bool(self, key, default):
        v = self.get(key, "")
        if v == "":
            return default
        return v.strip().lower() in ("1", "true", "yes", "y", "on")

    def get_float(self, key, default):
        v = self.get(key, "")
        return float(v) if v != "" else default

    def get_list(self, key, default=()):
        v = self.get(key, "")
        if v == "":
            return list(default)
        return [p.strip() for p in v.split(",") if p.strip()]

    def get_map(self, key):
        """'A=1,B=2,C=' -> {'A':'1','B':'2','C':''}"""
        out = {}
        for part in self.get(key, "").split(","):
            part = part.strip()
            if not part:
                continue
            if "=" not in part:
                raise SystemExit(f"{self.path}: '{key}' needs NAME=VALUE pairs, got '{part}'")
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
        return out

    def secret(self, base):
        """Password of <base>: the env var named in <base>_password_env if set, else <base>_password."""
        env_name = self.get(f"{base}_password_env", "")
        if env_name:
            v = os.environ.get(env_name, "")
            if v:
                return v
        return self.get(f"{base}_password", "")


# ------------------------------------------------------------------------------------- logging

class Log:
    def __init__(self, path, secrets):
        self.fh = open(path, "a", encoding="utf-8") if path else None
        self.secrets = sorted([s for s in secrets if s], key=len, reverse=True)
        self.errors = []
        self.warnings = []

    def scrub(self, text):
        text = str(text)
        for s in self.secrets:
            text = text.replace(s, "********")
        return text

    def _write(self, level, msg):
        line = (f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} "
                f"{level:5s} {self.scrub(msg)}")
        print(line, flush=True)
        if self.fh:
            self.fh.write(line + "\n")
            self.fh.flush()

    def info(self, msg):
        self._write("INFO", msg)

    def warn(self, msg):
        self.warnings.append(self.scrub(msg))
        self._write("WARN", msg)

    def error(self, msg):
        self.errors.append(self.scrub(msg))
        self._write("ERROR", msg)

    def close(self):
        if self.fh:
            self.fh.close()


# --------------------------------------------------------------------------------------- duckdb

class DuckError(RuntimeError):
    pass


def sql_str(value):
    """A SQL single-quoted string literal."""
    return "'" + str(value).replace("'", "''") + "'"


def sql_ident(name):
    """A SQL double-quoted identifier (pivot tables and KPI names need it: hyphens, case, '%')."""
    return '"' + str(name).replace('"', '""') + '"'


def plain_env():
    """os.environ without the variables that switch the DuckDB CLI out of plain CSV output."""
    return {k: v for k, v in os.environ.items() if k not in AGENT_ENV_VARS}


def sql_path(path):
    """A path DuckDB can read on either platform."""
    return sql_str(str(path).replace(os.sep, "/"))


class Duck:
    """Runs SQL in the DuckDB CLI. Each call gets the settings, the DuckLake attach and,
    only when it is needed, the Postgres attach (attaching Postgres costs seconds)."""

    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.cli = cfg.get("duckdb_cli", "duckdb")
        self.catalog = cfg.get("ducklake_catalog_alias", "gsb")
        self.def_catalog = "pgdef"
        self.tmpdir = tempfile.mkdtemp(prefix="mocn-plmn-export-")
        os.chmod(self.tmpdir, stat.S_IRWXU)
        self.init_file = Path(self.tmpdir) / "empty-init.sql"
        self.init_file.write_text("", encoding="utf-8")
        self.base_preamble = self._settings() + self._ducklake_attach()
        self.pg_preamble = self._postgres_attach()
        self.calls = 0

    # ---- preamble pieces

    def _settings(self):
        cfg = self.cfg
        lines = ["SET TimeZone='UTC';"]
        ext_dir = cfg.get("duckdb_extension_directory", "")
        if ext_dir:
            lines.append(f"SET extension_directory={sql_str(ext_dir)};")
        threads = cfg.get("duckdb_threads", "")
        if threads:
            lines.append(f"SET threads={int(threads)};")
        mem = cfg.get("duckdb_memory_limit", "")
        if mem:
            lines.append(f"SET memory_limit={sql_str(mem)};")
        tmp = cfg.get("duckdb_temp_directory", "")
        if tmp:
            Path(tmp).mkdir(parents=True, exist_ok=True)
            lines.append(f"SET temp_directory={sql_str(tmp)};")
        keep_order = cfg.get_bool("duckdb_preserve_insertion_order", False)
        lines.append(f"SET preserve_insertion_order={'true' if keep_order else 'false'};")
        # The extensions must already be installed: the servers have no internet access.
        lines += ["LOAD ducklake;", "LOAD postgres;"]
        return "\n".join(lines) + "\n"

    def _ducklake_attach(self):
        cfg = self.cfg
        # ducklake_metadata_target overrides the Postgres settings (used by the local test, where
        # the catalog metadata is a DuckDB file instead of Postgres).
        target = cfg.get("ducklake_metadata_target", "")
        opts = ["READ_ONLY"]
        if not target:
            pw = cfg.secret("ducklake_metadata")
            dsn = " ".join(
                [
                    f"dbname={cfg.get('ducklake_metadata_database', required=True)}",
                    f"host={cfg.get('ducklake_metadata_host', required=True)}",
                    f"port={cfg.get('ducklake_metadata_port', '5432')}",
                    f"user={cfg.get('ducklake_metadata_user', required=True)}",
                ]
                + ([f"password={pw}"] if pw else [])
            )
            target = "ducklake:postgres:" + dsn
            opts.insert(0, f"METADATA_SCHEMA {sql_str(cfg.get('ducklake_metadata_schema', 'metadata'))}")
        data_path = cfg.get("ducklake_data_path", "")
        if data_path:
            opts.insert(0, f"DATA_PATH {sql_str(data_path)}")
        return f"ATTACH {sql_str(target)} AS {sql_ident(self.catalog)} ({', '.join(opts)});\n"

    def _postgres_attach(self):
        cfg = self.cfg
        pw = cfg.secret("kpidef")
        dsn = " ".join(
            [
                f"dbname={cfg.get('kpidef_database', required=True)}",
                f"host={cfg.get('kpidef_host', required=True)}",
                f"port={cfg.get('kpidef_port', '5432')}",
                f"user={cfg.get('kpidef_user', required=True)}",
            ]
            + ([f"password={pw}"] if pw else [])
        )
        return f"ATTACH {sql_str(dsn)} AS {sql_ident(self.def_catalog)} (TYPE postgres, READ_ONLY);\n"

    # ---- running

    def run(self, sql, need_pg=False):
        """Run SQL; return the single result set as (header, rows). Statements that produce no
        result (COPY, SET) print nothing, so one SELECT per call is what comes back."""
        self.calls += 1
        script = Path(self.tmpdir) / "stmt.sql"
        script.write_text(self.base_preamble + (self.pg_preamble if need_pg else "") + sql,
                          encoding="utf-8")
        cmd = [self.cli, "-init", str(self.init_file), "-batch", "-csv", "-nullvalue", "\\N"]
        env = plain_env()
        with open(script, "r", encoding="utf-8") as fh:
            proc = subprocess.run(cmd, stdin=fh, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=env)
        if proc.returncode != 0:
            raise DuckError(f"DuckDB exited {proc.returncode}:\n"
                            + self.log.scrub((proc.stderr or proc.stdout or "").strip()))
        if proc.stderr.strip():
            self.log.warn("duckdb: " + proc.stderr.strip().splitlines()[0])
        rows = list(csv.reader(proc.stdout.splitlines()))
        if not rows:
            return [], []
        header = rows[0]
        body = [[None if v == "\\N" else v for v in r] for r in rows[1:]]
        return header, body

    def version(self):
        proc = subprocess.run([self.cli, "--version"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, env=plain_env())
        if proc.returncode != 0:
            raise DuckError(f"'{self.cli} --version' failed: {proc.stdout.strip()}")
        lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
        return next((ln for ln in lines if ln.lstrip().startswith("v")), lines[-1] if lines else "?")

    def close(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)


# ------------------------------------------------------------------------------- table naming

def sanitise_part(value):
    """The data-transformer's rule: upper case, anything but A-Z 0-9 _ - becomes '_'."""
    return re.sub(r"[^A-Z0-9_-]", "_", str(value).upper())


def render_table_name(template, parts, additional_context):
    name = template
    for key, value in parts.items():
        name = name.replace("{" + key + "}", value)
    name = name.replace("{ADDITIONAL_CONTEXT}", sanitise_part(additional_context))
    # An empty part leaves a double underscore behind; the transformer drops the token with it.
    return re.sub(r"_+", "_", name).strip("_")


# --------------------------------------------------------------------------------------- steps

def load_plmn_kpis(duck, cfg, log):
    """The MOCN PLMN KPI definitions. Returns (list of dicts, {kpi_id: kpi_name})."""
    schema = cfg.get("kpidef_schema", required=True)
    table = cfg.get("kpidef_table", required=True)
    col = {
        "KPI_ID": cfg.get("kpidef_col_kpi_id", "KPI_ID"),
        "KPI_NAME": cfg.get("kpidef_col_kpi_name", "KPI_NAME"),
        "APPLICATION": cfg.get("kpidef_col_application", "APPLICATION"),
        "TIME_RESOLUTION": cfg.get("kpidef_col_time_resolution", "TIME_AGGREGATE"),
        "NETWORK_LEVEL": cfg.get("kpidef_col_network_level", "NETWORK_LEVEL"),
        "TECHNOLOGY": cfg.get("kpidef_col_technology", "TECHNOLOGY"),
        "VENDOR": cfg.get("kpidef_col_vendor", "VENDOR"),
    }
    name_pat = cfg.get("kpi_name_pattern", required=True)
    app_pat = cfg.get("application_pattern", required=True)
    esc = cfg.get("like_escape_char", "")
    esc_sql = f" ESCAPE {sql_str(esc)}" if esc else ""

    select = ", ".join(
        (f"CAST({sql_ident(col['KPI_ID'])} AS BIGINT) AS {sql_ident('KPI_ID')}"
         if alias == "KPI_ID" else f"{sql_ident(col[alias])} AS {sql_ident(alias)}")
        for alias in DEF_FIELDS)
    # Pushed down to Postgres as one statement: far cheaper than letting DuckDB scan the table.
    inner = (f"SELECT {select} FROM {sql_ident(schema)}.{sql_ident(table)} "
             f"WHERE {sql_ident(col['KPI_NAME'])} LIKE {sql_str(name_pat)}{esc_sql} "
             f"AND {sql_ident(col['APPLICATION'])} LIKE {sql_str(app_pat)}{esc_sql}")
    if "$kpidef$" in inner:
        raise SystemExit("a pattern or column name contains '$kpidef$', which cannot be quoted")
    sql = (f"SELECT * FROM postgres_query({sql_str(duck.def_catalog)}, "
           f"$kpidef${inner}$kpidef$) ORDER BY 1;\n")
    header, rows = duck.run(sql, need_pg=True)
    if not header:
        raise SystemExit(f"no rows came back from {schema}.{table}: check the kpidef_* settings "
                         f"and the two LIKE patterns")
    idx = {name: i for i, name in enumerate(header)}
    missing = [f for f in DEF_FIELDS if f not in idx]
    if missing:
        raise SystemExit(f"{schema}.{table}: these columns did not come back: {missing}")
    kpis = [{f: r[idx[f]] for f in DEF_FIELDS} for r in rows]
    log.info(f"{schema}.{table}: {len(kpis)} MOCN PLMN KPI definitions "
             f"({col['KPI_NAME']} LIKE {name_pat!r} AND {col['APPLICATION']} LIKE {app_pat!r})")

    ids, names = {}, {}
    for k in kpis:
        if not k["KPI_ID"] or not k["KPI_NAME"]:
            raise SystemExit(f"a KPI definition has a NULL id or name: {k}")
        kid = int(k["KPI_ID"])
        if kid in ids:
            raise SystemExit(f"KPI_ID {kid} appears twice ({ids[kid]} and {k['KPI_NAME']}): "
                             f"a column could not be mapped to one name")
        if k["KPI_NAME"] in names:
            raise SystemExit(f"KPI_NAME {k['KPI_NAME']} is used by KPI_ID {names[k['KPI_NAME']]} "
                             f"and {kid}: the CSV header would have a duplicate column")
        ids[kid] = k["KPI_NAME"]
        names[k["KPI_NAME"]] = kid
    return kpis, ids


def build_families(kpis, cfg, log):
    """One family per (APPLICATION, TIME_RESOLUTION, NETWORK_LEVEL, TECHNOLOGY, VENDOR)."""
    app_map = cfg.get_map("application_map")
    res_map = cfg.get_map("time_resolution_map")
    template = cfg.get("table_name_template", required=True)
    additional_context = cfg.get("additional_context", "")
    wanted = [v.upper() for v in cfg.get_list("vendors")]

    grouped = {}
    for k in kpis:
        app_raw = (k["APPLICATION"] or "").strip()
        if not app_raw:
            log.warn(f"KPI {k['KPI_ID']} ({k['KPI_NAME']}) has no APPLICATION: skipped")
            continue
        # APPLICATION may list several applications ("MOCN,GSB"): one family each, as the calculator does.
        for app in [a.strip() for a in app_raw.split(",") if a.strip()]:
            key = (app, k["TIME_RESOLUTION"], k["NETWORK_LEVEL"], k["TECHNOLOGY"], k["VENDOR"])
            grouped.setdefault(key, []).append(k)

    families, skipped = [], []
    for (app, res, lvl, tech, vendor), members in sorted(grouped.items(), key=lambda kv: str(kv[0])):
        parts = {
            "APPLICATION": sanitise_part(app_map.get(app, app)),
            "TIME_RESOLUTION": sanitise_part(res_map.get(res, res)),
            "NETWORK_LEVEL": sanitise_part(lvl),
            "TECHNOLOGY": sanitise_part(tech),
            "VENDOR": sanitise_part(vendor),
        }
        fam = {
            "application": app, "time_resolution": res, "network_level": lvl,
            "technology": tech, "vendor": (vendor or "").upper(),
            "table": render_table_name(template, parts, additional_context),
            "kpi_ids": sorted(int(m["KPI_ID"]) for m in members),
        }
        if wanted and fam["vendor"] not in wanted:
            skipped.append(f"{fam['table']} ({len(fam['kpi_ids'])} KPIs, vendor {fam['vendor']})")
            continue
        # Two families can render the same table name (two APPLICATION values mapped to the same
        # token). One table means one CSV, so merge their KPI ids instead of writing it twice.
        same = next((f for f in families if f["table"] == fam["table"]), None)
        if same:
            log.warn(f"{fam['table']}: two KPI families render this same table name "
                     f"({same['application']} and {fam['application']}); their KPI ids are merged "
                     f"into one CSV")
            same["kpi_ids"] = sorted(set(same["kpi_ids"]) | set(fam["kpi_ids"]))
            continue
        families.append(fam)
    for s in skipped:
        log.info(f"vendor not selected, family skipped: {s}")
    log.info(f"{len(families)} table(s) to export for vendors {wanted or ['<all>']}: "
             + ", ".join(f["table"] for f in families))
    return families


def schema_columns(duck, cfg):
    """{table_name: [(column_name, duckdb_type)]} for the whole pivot schema, in column order."""
    schema = cfg.get("pivot_schema", required=True)
    header, rows = duck.run(f"""
SELECT table_name, column_name, data_type FROM information_schema.columns
WHERE table_catalog = {sql_str(duck.catalog)} AND table_schema = {sql_str(schema)}
ORDER BY table_name, ordinal_position;
""")
    out = {}
    for table, column, dtype in rows:
        out.setdefault(table, []).append((column, TYPE_MAP.get(str(dtype).lower(), str(dtype).upper())))
    return out


def plan_columns(cols, kpi_id_to_name, family_ids, kpi_re, log, table):
    """
    Split a table's columns into the ones kept as they are and the PLMN KPI ones.
    Returns (keep, plmn, dropped, missing); keep/plmn are [(source_name, output_name, type)].
    """
    keep, plmn, dropped = [], [], []
    seen = set()
    for name, dtype in cols:
        m = kpi_re.match(name)
        if not m:
            keep.append((name, name, dtype))
            continue
        kid = int(m.group(1))
        if kid in kpi_id_to_name:
            plmn.append((name, kpi_id_to_name[kid], dtype))
            seen.add(kid)
        else:
            dropped.append(name)
    missing = sorted(set(family_ids) - seen)
    extra = sorted(seen - set(family_ids))
    if extra:
        log.warn(f"{table}: {len(extra)} PLMN KPI column(s) belong to another family but are "
                 f"exported anyway: {extra[:10]}")
    out_names = [o for _, o, _ in keep + plmn]
    dupes = sorted({n for n in out_names if out_names.count(n) > 1})
    if dupes:
        raise SystemExit(f"{table}: these output column names are not unique: {dupes}")
    return keep, plmn, dropped, missing


def period_predicate(cfg):
    col = sql_ident(cfg.get("period_column", "PERIOD_START_TIME"))
    f = cfg.get("period_start_time_from", required=True)
    t = cfg.get("period_start_time_to", required=True)
    for v in (f, t):
        try:
            datetime.strptime(v, TS_FMT)
        except ValueError:
            raise SystemExit("period_start_time_from/to must be 'YYYY-MM-DD HH:MM:SS' (UTC), "
                             f"got {v!r}")
    if f > t:
        raise SystemExit(f"period_start_time_from ({f}) is after period_start_time_to ({t})")
    # Both ends inclusive.
    return (f"{col} >= TIMESTAMPTZ {sql_str(f + '+00')} AND {col} <= TIMESTAMPTZ {sql_str(t + '+00')}",
            f, t)


def csv_name(cfg, fam, pst_from, pst_to):
    template = cfg.get("csv_file_template", "PLMN_{VENDOR}_{TABLE}_{FROM}_{TO}.csv")

    def stamp(s):
        return s.replace("-", "").replace(":", "").replace(" ", "T") + "Z"

    name = (template
            .replace("{VENDOR}", fam["vendor"])
            .replace("{TECHNOLOGY}", sanitise_part(fam["technology"]))
            .replace("{APPLICATION}", sanitise_part(fam["application"]))
            .replace("{TABLE}", fam["table"])
            .replace("{FROM}", stamp(pst_from))
            .replace("{TO}", stamp(pst_to)))
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def agg_select(side, columns, with_sums):
    """count(col) for every column, sum(col) for the numeric ones: one scan, one row."""
    parts = [f"{sql_str(side)} AS side", "count(*) AS n_rows"]
    parts += [f"count({sql_ident(n)}) AS c{i}" for i, (n, _) in enumerate(columns)]
    if with_sums:
        parts += [f"sum({sql_ident(n)}) AS s{i}" for i, (n, t) in enumerate(columns)
                  if t in NUMERIC_TYPES]
    return "SELECT " + ", ".join(parts)


def export_table(duck, cfg, log, fam, cols, kpi_id_to_name, kpi_re, out_dir,
                 pred, pst_from, pst_to, dry_run):
    table = fam["table"]
    schema = cfg.get("pivot_schema", required=True)
    fq = f"{sql_ident(duck.catalog)}.{sql_ident(schema)}.{sql_ident(table)}"
    delim = cfg.get("csv_delimiter", ",")
    base = {"table": table, "vendor": fam["vendor"], "csv_file": "", "source_rows": "",
            "csv_rows": "", "kept_columns": "", "plmn_columns": "", "dropped_k_columns": "",
            "seconds": 0.0, "detail": ""}

    keep, plmn, dropped, missing = plan_columns(cols, kpi_id_to_name, fam["kpi_ids"], kpi_re,
                                                log, table)
    base.update({"kept_columns": len(keep), "plmn_columns": len(plmn),
                 "dropped_k_columns": len(dropped)})
    log.info(f"{table}: {len(cols)} columns in the table -> {len(keep)} kept as they are, "
             f"{len(plmn)} PLMN KPI columns renamed, {len(dropped)} non-PLMN K_ columns left out")
    if missing:
        msg = (f"{table}: {len(missing)} PLMN KPI(s) of this family have no column in the table "
               f"(nothing was ever calculated for them): {missing[:10]}"
               + (" ..." if len(missing) > 10 else ""))
        (log.error if cfg.get_bool("fail_on_missing_kpi_column", False) else log.warn)(msg)
    if not plmn:
        log.warn(f"{table}: no MOCN PLMN KPI column in this table, nothing to export")
        return dict(base, status="SKIPPED_NO_PLMN_COLUMN", detail="no PLMN KPI column in the table")

    out_path = (out_dir / csv_name(cfg, fam, pst_from, pst_to)).resolve()
    base["csv_file"] = out_path.name
    if out_path.exists() and not cfg.get_bool("overwrite_existing", True):
        raise SystemExit(f"{out_path} exists and overwrite_existing=false")
    if dry_run:
        log.info(f"{table}: --dry-run, would write {out_path}")
        return dict(base, status="DRY_RUN")

    out_cols = [(o, t) for _, o, t in keep + plmn]
    src_cols = [(s, t) for s, _, t in keep + plmn]
    select_list = ",\n         ".join(f"{sql_ident(s)} AS {sql_ident(o)}" for s, o, _ in keep + plmn)

    order_by = cfg.get("csv_order_by", "")
    order_sql = ""
    if order_by:
        names = {o for o, _ in out_cols}
        bad = [c for c in [p.strip() for p in order_by.split(",")] if c not in names]
        if bad:
            raise SystemExit(f"csv_order_by names columns that {table} does not export: {bad}")
        order_sql = "\n  ORDER BY " + ", ".join(sql_ident(c.strip()) for c in order_by.split(","))

    mode = cfg.get("validation", "full").strip().lower()
    if mode not in ("full", "counts", "off"):
        raise SystemExit(f"validation must be full, counts or off, got {mode!r}")

    sql = f"""
COPY (
  SELECT {select_list}
  FROM {fq}
  WHERE {pred}{order_sql}
) TO {sql_path(out_path)}
  (FORMAT csv, HEADER true, DELIMITER {sql_str(delim)}, QUOTE '"', ESCAPE '"');
"""
    if mode != "off":
        read_csv = (f"read_csv({sql_path(out_path)}, header=true, delim={sql_str(delim)}, "
                    f"auto_detect=false, columns={{"
                    + ", ".join(f"{sql_str(n)}: {sql_str(t)}" for n, t in out_cols) + "})")
        sql += (agg_select("source", src_cols, mode == "full") + f"\nFROM {fq} WHERE {pred}\n"
                "UNION ALL BY NAME\n"
                + agg_select("csv", out_cols, mode == "full") + f"\nFROM {read_csv};\n")

    t0 = time.time()
    header, rows = duck.run(sql)
    seconds = round(time.time() - t0, 1)
    base["seconds"] = seconds
    size_mib = out_path.stat().st_size / (1024 * 1024)
    log.info(f"{table}: written {out_path.name} ({size_mib:,.1f} MiB) in {seconds:,.1f}s")
    base["plmn_map"] = [(s, o) for s, o, _ in plmn]

    if mode == "off":
        log.warn(f"{table}: validation=off, the CSV was NOT checked against the source")
        return dict(base, status="EXPORTED_NOT_VALIDATED", detail="validation=off")
    return dict(base, **validate(cfg, log, table, out_cols, out_path, delim, header, rows, mode))


# ---------------------------------------------------------------------------------- validation

def validate(cfg, log, table, out_cols, out_path, delim, header, rows, mode):
    expected_header = [c for c, _ in out_cols]

    # 1. the header, read straight from the file
    with open(out_path, "r", encoding="utf-8", newline="") as fh:
        first = fh.readline()
    actual_header = next(csv.reader([first.rstrip("\r\n")], delimiter=delim)) if first else []
    if actual_header != expected_header:
        extra = [c for c in actual_header if c not in expected_header]
        miss = [c for c in expected_header if c not in actual_header]
        return {"status": "FAILED_HEADER",
                "detail": f"CSV header differs: {len(actual_header)} vs "
                          f"{len(expected_header)} columns; only in CSV {extra[:5]}, "
                          f"missing {miss[:5]}"}

    # 2. the aggregates of both sides
    if len(rows) != 2 or "side" not in header:
        return {"status": "FAILED_VALIDATION",
                "detail": f"the validation query returned {len(rows)} row(s), expected 2"}
    byside = {r[header.index("side")]: r for r in rows}
    if "source" not in byside or "csv" not in byside:
        return {"status": "FAILED_VALIDATION", "detail": f"unexpected sides {sorted(byside)}"}
    src, out = byside["source"], byside["csv"]
    n_src, n_out = int(src[header.index("n_rows")]), int(out[header.index("n_rows")])

    problems = []
    if n_src != n_out:
        problems.append(f"row count: source {n_src:,} vs CSV {n_out:,}")
    tol = cfg.get_float("sum_rel_tolerance", 1e-12)
    for i, (name, dtype) in enumerate(out_cols):
        ci = header.index(f"c{i}")
        a, b = int(src[ci]), int(out[ci])
        if a != b:
            problems.append(f"{name}: non-NULL count source {a:,} vs CSV {b:,}")
        if f"s{i}" in header:
            si = header.index(f"s{i}")
            sa, sb = src[si], out[si]
            if (sa is None) != (sb is None):
                problems.append(f"{name}: SUM source {sa} vs CSV {sb}")
            elif sa is not None:
                fa, fb = float(sa), float(sb)
                ok = (sa == sb or fa == fb) if dtype in EXACT_SUM_TYPES else (
                    fa == fb or abs(fa - fb) <= tol * max(abs(fa), abs(fb)))
                if not ok:
                    problems.append(f"{name}: SUM source {sa} vs CSV {sb}")
        if len(problems) > 20:
            problems.append("... more problems not listed")
            break

    if problems:
        for p in problems:
            log.error(f"{table}: {p}")
        return {"status": "FAILED_VALIDATION", "source_rows": n_src, "csv_rows": n_out,
                "detail": "; ".join(problems[:5])}

    checked = ("row count, header, non-NULL count per column"
               + (", SUM per numeric column" if mode == "full" else ""))
    log.info(f"{table}: VALIDATED {n_src:,} rows, {len(out_cols)} columns ({checked})")
    return {"status": "OK", "source_rows": n_src, "csv_rows": n_out, "detail": checked}


# -------------------------------------------------------------------------------------- output

SUMMARY_FIELDS = ["table", "vendor", "status", "csv_file", "source_rows", "csv_rows",
                  "kept_columns", "plmn_columns", "dropped_k_columns", "seconds", "detail"]


def write_summary(path, results):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=SUMMARY_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in results:
            w.writerow(r)


def write_column_map(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["table", "csv_file", "source_column", "kpi_id", "csv_column"])
        w.writerows(rows)


# ---------------------------------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description="Export MOCN PLMN KPI data from DuckLake to CSV.")
    ap.add_argument("config", help="property file: dev.properties | uat.properties | prod.properties")
    ap.add_argument("--dry-run", action="store_true",
                    help="resolve the KPIs and the tables and report; write no CSV")
    args = ap.parse_args(argv)

    cfg = Config(load_properties(args.config), args.config)
    out_dir = Path(cfg.get("output_dir", required=True)).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    log = Log(out_dir / cfg.get("log_file", "export_run.log"),
              secrets=[cfg.secret("ducklake_metadata"), cfg.secret("kpidef")])

    rc, duck, started = 1, None, time.time()
    try:
        log.info(f"config {args.config}" + (" (--dry-run)" if args.dry_run else ""))
        log.info(f"output directory {out_dir.resolve()}")
        duck = Duck(cfg, log)
        log.info(f"duckdb CLI: {duck.version()}")

        pred, pst_from, pst_to = period_predicate(cfg)
        log.info(f"PERIOD_START_TIME window (UTC, both ends inclusive): {pst_from} .. {pst_to}")

        kpis, kpi_id_to_name = load_plmn_kpis(duck, cfg, log)
        families = build_families(kpis, cfg, log)
        if not families:
            raise SystemExit("no family to export: check 'vendors' and the two LIKE patterns")

        kpi_re = re.compile(KPI_COL_RE_TEMPLATE.format(
            prefix=re.escape(cfg.get("kpi_column_prefix", "K_"))))
        catalog_cols = schema_columns(duck, cfg)
        log.info(f"{cfg.get('ducklake_catalog_alias', 'gsb')}.{cfg.get('pivot_schema')}: "
                 f"{len(catalog_cols)} table(s) in the catalog")

        results, colmap = [], []
        for fam in families:
            if fam["table"] not in catalog_cols:
                msg = (f"{fam['table']}: not in {cfg.get('ducklake_catalog_alias', 'gsb')}."
                       f"{cfg.get('pivot_schema')}, so the {len(fam['kpi_ids'])} PLMN KPIs of "
                       f"{fam['vendor']}/{fam['technology']} are not exported")
                (log.error if cfg.get_bool("fail_on_missing_table", True) else log.warn)(msg)
                results.append({"table": fam["table"], "vendor": fam["vendor"],
                                "status": "MISSING_TABLE", "seconds": 0.0,
                                "detail": "table not found in the catalog"})
                continue
            try:
                r = export_table(duck, cfg, log, fam, catalog_cols[fam["table"]], kpi_id_to_name,
                                 kpi_re, out_dir, pred, pst_from, pst_to, args.dry_run)
            except DuckError as exc:
                log.error(f"{fam['table']}: {exc}")
                r = {"table": fam["table"], "vendor": fam["vendor"], "status": "FAILED",
                     "seconds": 0.0, "detail": str(exc).splitlines()[0][:300]}
            results.append(r)
            for src, out_name in r.get("plmn_map", []):
                colmap.append([fam["table"], r["csv_file"], src, kpi_re.match(src).group(1), out_name])

        summary = out_dir / "_EXPORT_SUMMARY.csv"
        write_summary(summary, results)
        if colmap:
            write_column_map(out_dir / "_PLMN_KPI_COLUMN_MAP.csv", colmap)

        good = [r for r in results if r["status"] in ("OK", "DRY_RUN")]
        bad = [r for r in results if r["status"] not in ("OK", "DRY_RUN", "SKIPPED_NO_PLMN_COLUMN")]
        total = sum(int(r["source_rows"]) for r in results
                    if str(r.get("source_rows", "")).isdigit())
        for r in bad:
            log.error(f"{r['table']}: {r['status']} {r['detail']}")
        log.info(f"summary: {len(good)}/{len(results)} table(s) "
                 f"{'planned' if args.dry_run else 'exported and validated'}, {total:,} rows, "
                 f"{len(log.warnings)} warning(s), {len(log.errors)} error(s), "
                 f"{duck.calls} duckdb call(s), {time.time() - started:,.0f}s")
        log.info(f"summary file {summary}")
        rc = 0 if (not bad and not log.errors) else 2
    except SystemExit as exc:
        if exc.code not in (0, None):
            log.error(exc)
        rc = exc.code if isinstance(exc.code, int) and exc.code else 1
    except Exception as exc:  # noqa: BLE001 - one-off tool: report everything, swallow nothing
        log.error(f"{type(exc).__name__}: {exc}")
        rc = 1
    finally:
        if duck:
            duck.close()
        log.info("RESULT: SUCCESS" if rc == 0 else f"RESULT: FAILED (exit {rc})")
        log.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
