"""Read-only dump of an Antigravity conversation DB (verify a Notion task is visible)."""
import glob
import os
import sqlite3
import sys

pattern = sys.argv[1] if len(sys.argv) > 1 else "*"
root = os.path.expanduser("~/.gemini/antigravity/conversations")
for path in sorted(glob.glob(os.path.join(root, pattern + "*"))):
    print("==", path, os.path.getsize(path), "bytes")
    db = sqlite3.connect(path)
    for (table,) in db.execute("select name from sqlite_master where type='table'"):
        cols = [r[1] for r in db.execute(f"pragma table_info({table})")]
        count = db.execute(f"select count(*) from {table}").fetchone()[0]
        print(f"  {table}: {count} rows, cols={cols}")
        for row in db.execute(f"select * from {table} limit 3"):
            print("   ", {c: (str(v)[:160] if v is not None else None) for c, v in zip(cols, row)})
