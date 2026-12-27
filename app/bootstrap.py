"""Business database bootstrap without starting HTTP handlers or workers.

Run with python -m app.bootstrap only in an approved business environment.
Existing business startup invokes the same idempotent sequence.
"""
from app.operation_mode import require_business


def bootstrap_business_data() -> None:
    require_business()
    from app.database import init_db, migrate_from_json

    init_db()
    migrate_from_json()
    from app.trading_ledger import bootstrap_ledger

    bootstrap_ledger()


if __name__ == "__main__":
    bootstrap_business_data()
