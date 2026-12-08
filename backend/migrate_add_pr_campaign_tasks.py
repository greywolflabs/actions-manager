#!/usr/bin/env python3
"""
Store PR campaign tasks in the database (#2494).

Progress, outcome and request ids of each campaign used to live in one
process's memory: a restart forgot them, and two workers each had their own.
Idempotent for SQLite and PostgreSQL via SQLAlchemy's checkfirst support.
"""

import sys

from database import engine
from models import PrCampaignTask, PrCampaignTaskRequest


def main() -> int:
    try:
        PrCampaignTask.__table__.create(bind=engine, checkfirst=True)
        PrCampaignTaskRequest.__table__.create(bind=engine, checkfirst=True)
        print("🎉 PR campaign tasks migration completed")
        return 0
    except Exception as e:
        print(f"❌ Migration failed: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
