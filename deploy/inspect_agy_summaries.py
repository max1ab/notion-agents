"""Check whether a conversation id appears in Antigravity app/CLI summary indexes."""
import os
import sqlite3
import sys

needle = sys.argv[1] if len(sys.argv) > 1 else ""
for name in ("antigravity/conversation_summaries.db", "antigravity-cli/conversation_summaries.db"):
    path = os.path.expanduser("~/.gemini/" + name)
    db = sqlite3.connect(path)
    print("==", name)
    for (table,) in db.execute("select name from sqlite_master where type='table'"):
        cols = [r[1] for r in db.execute(f"pragma table_info({table})")]
        count = db.execute(f"select count(*) from {table}").fetchone()[0]
        print(f"   {table}: {count} rows, cols={cols}")
        if not needle:
            continue
        for row in db.execute(f"select * from {table}"):
            if any(needle in str(value) for value in row):
                print("    HIT:", {c: str(v)[:200] for c, v in zip(cols, row)})
    if needle:
        for row in db.execute("select chunk_index, chunk_first_step, chunk_last_step, step_count, "
                              "agent_step_byte_offsets, user_step_byte_offsets, agent_body "
                              "from conversations_fts where conversation_id=? order by chunk_index", (needle,)):
            print("    FTS:", row[:6], repr(row[6])[:300])
