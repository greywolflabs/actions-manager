"""
Database Migration: MCP token columns on auth_sessions (#2495)

Adds kind ("browser" or "mcp"), scope and label, so MCP tokens can be listed,
revoked and limited to the access they were issued with. Existing rows become
"legacy" sessions: tokens issued before this migration are indistinguishable
from sign-ins, so they keep working until they expire but can't manage MCP
tokens (auth.SESSION_KIND_LEGACY).
"""

import sys
from sqlalchemy import text
from database import engine, SessionLocal

COLUMNS = {
    # The default fills the existing rows; new rows always set kind.
    "kind": "VARCHAR(20) NOT NULL DEFAULT 'legacy'",
    "scope": "VARCHAR(20) NULL",
    "label": "VARCHAR(100) NULL",
}


def migrate():
    db = SessionLocal()
    try:
        if str(engine.url).startswith("postgresql"):
            for name, definition in COLUMNS.items():
                db.execute(text(f"ALTER TABLE auth_sessions ADD COLUMN IF NOT EXISTS {name} {definition}"))
        else:
            existing = {row[1] for row in db.execute(text("PRAGMA table_info(auth_sessions)")).fetchall()}
            if not existing:
                print("⏭️  auth_sessions does not exist yet; its creation adds these columns")
                return
            for name, definition in COLUMNS.items():
                if name not in existing:
                    db.execute(text(f"ALTER TABLE auth_sessions ADD COLUMN {name} {definition}"))
        db.commit()
        print("✅ auth_sessions has kind, scope and label")
    except Exception as e:
        print(f"❌ Migration failed: {e}")
        db.rollback()
        sys.exit(1)
    finally:
        db.close()


if __name__ == "__main__":
    migrate()
