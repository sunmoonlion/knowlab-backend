"""Check one historical author receipt. Only --record-new can create a holding."""

import argparse
import asyncio
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.application.errors.exceptions import AppException
from app.infrastructure.external.author_method import author_notice
from app.infrastructure.external.method_holding import report
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from app.infrastructure.storage.postgres import get_postgres


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--method-id", required=True, type=UUID)
    parser.add_argument("--version", required=True, type=int)
    parser.add_argument("--record-new", action="store_true")
    args = parser.parse_args()
    db = get_postgres()
    try:
        await db.init()
        async with db.session_factory() as session:
            record = await SqlKnowlabRepository(session).method_version(
                args.method_id, args.version
            )
            if record is None:
                raise ValueError("Missing version")
            notice = author_notice(record)
    except (SQLAlchemyError, OSError):
        raise SystemExit("来源库不可用，未发起交接。") from None
    except (AppException, ValueError, KeyError):
        raise SystemExit("原始依据不足，未发起交接。") from None
    finally:
        await db.shutdown()
    await report(notice, record_new=args.record_new)


if __name__ == "__main__":
    asyncio.run(main())
