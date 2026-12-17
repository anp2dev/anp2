"""SQLite subprocess that runs each D1 batch in one write transaction."""
import json
import sqlite3
import sys
from pathlib import Path

db = sqlite3.connect(":memory:", isolation_level=None)
db.row_factory = sqlite3.Row
db.execute("PRAGMA foreign_keys=ON")
for migration in sys.argv[1:]:
    db.executescript(Path(migration).read_text(encoding="utf-8"))

for line in sys.stdin:
    try:
        statements = json.loads(line)
        db.execute("BEGIN IMMEDIATE")
        results = []
        for sql, args in statements:
            cursor = db.execute(sql, args)
            rows = [dict(row) for row in cursor] if cursor.description else []
            results.append({"results": rows, "meta": {"changes": max(0, cursor.rowcount)}})
        db.execute("COMMIT")
        print(json.dumps({"results": results}), flush=True)
    except Exception as error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        print(json.dumps({"error": str(error)}), flush=True)
