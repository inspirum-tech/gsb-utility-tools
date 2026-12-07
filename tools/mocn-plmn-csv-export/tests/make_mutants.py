"""Write defective copies of the export script, to prove the validation catches real problems."""
import sys
from pathlib import Path

src = Path(sys.argv[1]).read_text(encoding="utf-8")
out = Path(__file__).resolve().parent

ANCHOR = None
for line in src.splitlines():
    if line.strip().startswith("select_list = "):
        ANCHOR = line
assert ANCHOR, "select_list line not found"
PICK = '\n    _p = [(s, o) for s, o, _ in plmn][-1]'

MUTANTS = {
    # M1: the export silently drops rows
    "M1_drop_rows": ("  WHERE {pred}{order_sql}\n) TO",
                     "  WHERE {pred}{order_sql}\n  LIMIT 5\n) TO"),
    # M2: one KPI value column is written wrong (doubled)
    "M2_bad_values": (ANCHOR, ANCHOR + PICK +
                      '\n    select_list = select_list.replace('
                      'f"{sql_ident(_p[0])} AS {sql_ident(_p[1])}", '
                      'f"{sql_ident(_p[0])} * 2 AS {sql_ident(_p[1])}")'),
    # M3: some values of one KPI column are lost (written as NULL)
    "M3_lost_values": (ANCHOR, ANCHOR + PICK +
                       '\n    select_list = select_list.replace('
                       'f"{sql_ident(_p[0])} AS {sql_ident(_p[1])}", '
                       'f"CASE WHEN SITE_ID % 2 = 0 THEN NULL ELSE {sql_ident(_p[0])} END '
                       'AS {sql_ident(_p[1])}")'),
    # M4: one column is written under the wrong name
    "M4_bad_header": (ANCHOR, ANCHOR + PICK +
                      '\n    select_list = select_list.replace('
                      'f"AS {sql_ident(_p[1])}", \'AS "WRONG_NAME"\')'),
}

for name, (old, new) in MUTANTS.items():
    assert old in src, f"{name}: anchor missing"
    (out / f"{name}.py").write_text(src.replace(old, new, 1), encoding="utf-8")
    print("wrote", name)
