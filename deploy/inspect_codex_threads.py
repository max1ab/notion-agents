"""Print recent Codex desktop thread rows for verification (read-only)."""
import os
import sqlite3

db = sqlite3.connect(os.path.expanduser("~/.codex/state_5.sqlite"))
tables = [r[0] for r in db.execute("select name from sqlite_master where type='table'")]
print("tables:", tables)
print("sources:", db.execute("select source, thread_source, count(*) from threads group by source, thread_source").fetchall())
for table in tables:
    if "thread" not in table:
        continue
    cols = [r[1] for r in db.execute(f"pragma table_info({table})")]
    print(f"\n== {table} {cols}")
    for row in db.execute(f"select * from {table} order by rowid desc limit 6"):
        print({c: (str(v)[:70] if v is not None else None) for c, v in zip(cols, row)})
