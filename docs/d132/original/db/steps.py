"""Offline SQL emitter for 0004_qingluan_v2_foundation (51 atomic checked transactions)."""
import hashlib
import json
from pathlib import Path

base = Path(__file__).resolve().parent
rev = "0004_qingluan_v2_foundation"
plan = json.loads((base / "fk_plan.json").read_text(encoding="utf-8"))

def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

def begin() -> str:
    return "BEGIN;\nSET LOCAL lock_timeout='200ms';\nSET LOCAL statement_timeout='3s';\n"

def source() -> str:
    files = sorted(base.glob("0?_*.sql"))
    return "\n".join(f.read_text(encoding="utf-8") for f in files)

def initial() -> str:
    raw = source()
    return begin() + raw + f"\nINSERT INTO public.notify_migration_substeps VALUES ('{rev}',1,'foundation','{sha(raw)}');\nCOMMIT;\n"

def fk(x: dict) -> str:
    t, n, c, p, v, k, ddl = (x[j] for j in ("table", "name", "column", "parent", "validate", "step", "sql"))
    step = n + ("_validate" if v else "_add")
    return begin() + f"""DO $migration$
DECLARE stamped boolean;
BEGIN
  PERFORM pg_advisory_xact_lock(132, 4);
  IF NOT EXISTS (SELECT 1 FROM public.notify_migration_substeps WHERE migration_rev='{rev}' AND step_no=1 AND ddl_sha256='{sha(source())}') THEN
    RAISE EXCEPTION 'foundation drift';
  END IF;
  SELECT EXISTS (SELECT 1 FROM public.notify_migration_substeps WHERE migration_rev='{rev}' AND step_no={k} AND step_name='{step}' AND ddl_sha256='{sha(ddl)}') INTO stamped;
  IF NOT stamped THEN
    IF NOT EXISTS (SELECT FROM public.notify_migration_substeps WHERE migration_rev='{rev}' AND step_no={k - 1}) THEN RAISE EXCEPTION 'gap'; END IF;
    {ddl};
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint f
    JOIN pg_attribute a ON a.attrelid=f.conrelid AND a.attname='{c}' AND NOT a.attisdropped
    JOIN pg_attribute b ON b.attrelid=f.confrelid AND b.attname='id' AND NOT b.attisdropped
    WHERE f.conrelid='public.{t}'::regclass AND f.confrelid='public.{p}'::regclass AND f.conname='{n}'
      AND f.contype='f' AND f.conkey=ARRAY[a.attnum] AND f.confkey=ARRAY[b.attnum]
      AND f.confdeltype='r' AND f.confupdtype='a' AND NOT f.condeferrable AND (f.convalidated OR NOT {str(v).lower()})
  ) THEN RAISE EXCEPTION 'constraint drift {n}'; END IF;
  IF NOT stamped THEN INSERT INTO public.notify_migration_substeps VALUES ('{rev}',{k},'{step}','{sha(ddl)}'); END IF;
END $migration$;
COMMIT;
"""

if __name__ == "__main__":
    import sys
    k = int(sys.argv[1])
    if not 1 <= k <= 51:
        raise ValueError(k)
    print(initial() if k == 1 else fk(plan[k - 2]))
