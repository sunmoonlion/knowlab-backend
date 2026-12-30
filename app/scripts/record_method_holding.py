"""Check one historical author receipt. Only --record-new can create a holding."""

import argparse
import asyncio
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.application.errors.exceptions import AppException
from app.application.ports.knowbots import MethodVersionRecord
from app.application.services.formal_methods import admitted_definition, frozen_payload
from app.domain.knowbots.formal_method_admission import FreezeFormalMethod
from app.infrastructure.external.method_holding import (
    HoldingNotice,
    fingerprint,
    report,
)
from app.infrastructure.repositories.knowbots import SqlKnowlabRepository
from app.infrastructure.storage.postgres import get_postgres


def author_notice(record: MethodVersionRecord) -> HoldingNotice:
    definition = admitted_definition(record)
    frozen = frozen_payload(record)
    v = frozen.validation
    p = record.provenance
    command = FreezeFormalMethod(
        request_id=v.request_id,
        revision=v.revision,
        run_id=v.run_id,
        visibility=frozen.visibility,
    )
    kind = "tool" if definition.procedure.kind == "direct" else "expert"
    if (
        p["confirmed_by"] != record.owner_subject
        or v.workdraft_id != record.source_workdraft_id
        or p["workdraft_id"] != str(v.workdraft_id)
        or p["revision"] != v.revision
        or p["method_kind"] != kind
        or command.digest() != record.command_digest
    ):
        raise ValueError("Inconsistent freeze")
    info = definition.capability_declaration
    ports = definition.interfaces()
    return HoldingNotice(
        method_id=record.method_id,
        version=record.version,
        digest=record.digest,
        kind=kind,
        operation=v.run_id,
        subject=record.owner_subject,
        author=record.owner_subject,
        proof=fingerprint(frozen.model_dump(mode="json", by_alias=True)),
        issued_at=record.created_at,
        title=info.title,
        purpose=info.purpose,
        inputs=[i["slot"]["description"] for i in ports["inputs"].values()],
        outputs=[i["slot"]["description"] for i in ports["outputs"].values()],
        conditions=list(info.applies_when)
        + [f"不适用 · {item}" for item in info.excludes],
    )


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
