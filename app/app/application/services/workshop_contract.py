"""Validate the handoff before any command and before displaying a private reply."""

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator

from app.application.errors.exceptions import BadGatewayError, ValidationError
from app.domain.knowbots.manual_release import manifest_digest


@lru_cache(maxsize=1)
def _contract():
    path = files("app.domain.knowbots").joinpath("workshop-editor-v1.generated.json")
    contract = json.loads(path.read_text(encoding="utf-8"))
    if (
        contract["contract"] != "workshop-editor-v1"
        or contract["provider"] != "knowbench-backend"
    ):
        raise ValueError("Unexpected workshop contract")
    return (
        Draft202012Validator(contract["request"]),
        Draft202012Validator(contract["response"]),
    )


def validate_request(command: dict[str, Any]) -> None:
    try:
        valid = _contract()[0].is_valid(command)
    except (RecursionError, ValueError, TypeError):
        valid = False
    if not valid:
        raise ValidationError(code="workshop_command_invalid")


def _matches(
    action: str, result: dict[str, Any] | None, command: dict[str, Any], candidate: str
) -> bool:
    if action == "explanation":
        body = command["body"]
        request = body.get("approval", body)
        op = request["operation_id"]
        if result is None:
            return body["action"] == "check" and op is None
        receipt = result.get("receipt")
        return (
            result.get("draft_id") == candidate
            and "offer" in result
            and (op is None or op == result["operation_id"])
            and all(
                request[key] == result[key]
                for key in ("stamp", "revision", "first_line", "last_line")
                if key in request
            )
            and ("basis" not in request or request["basis"] == result["offer"]["basis"])
            and (
                not receipt
                or (
                    receipt["draft_id"] == candidate
                    and receipt["action"] == "explain"
                    and all(
                        receipt[key] == result[key]
                        for key in (
                            "operation_id",
                            "revision",
                            "first_line",
                            "last_line",
                        )
                    )
                )
            )
        )
    if result is None:
        return action in ("open", "check_adoption", "trials", "suggestions")
    body = command.get("body", {})
    if action == "inspect":
        return (
            result.get("candidate_id") == body["candidate_id"]
            and result.get("revision") == body["revision"]
        )
    if action == "candidate":
        pin = result.get("source", {})
        return (
            pin.get("draft_id") == candidate
            and pin.get("revision") == command["revision"]
            and pin.get("stamp") == command["stamp"]
            and pin.get("origin") is None
            and "program_contract" in pin
        )
    if action == "review_trial":
        return result.get("trial_id") == body["trial_id"] and "basis" in result
    if action in ("approve_trial", "trials", "stop"):
        if result.get("fee_confirmed") and (
            result.get("amount") is None or result.get("seconds") is None
        ):
            return False
        expected = (
            command.get("operation") or command.get("trial_id") or body.get("trial_id")
        )
        observed = result.get("verified_environment")
        if observed:
            version = observed["version"]
            if result["requested_python"] not in (
                version,
                version.rsplit(".", 1)[0],
            ) or result["failure"] in ("environment", "delivery"):
                return False
        elif result.get("state") == "succeeded":
            return False
        return (
            "task_id" in result
            and (not expected or result.get("trial_id") == expected)
            and result.get("source")
            == {key: body[key] for key in ("draft_id", "revision", "stamp", "digest")}
        )
    if action in ("review_suggestion", "request_suggestion", "suggestions", "choose"):
        if action == "review_suggestion" and "material" in result:
            return True
        op = command.get("operation") or body.get("operation_id")
        return (
            result.get("draft_id") == candidate
            and "state" in result
            and (not op or result.get("operation_id") == op)
        )
    if (
        result.get("draft_id") != candidate
        or "fields" not in result
        or result.get("origin") is not None
    ):
        return False
    if action == "save":
        return (
            result.get("revision") == body["revision"] + 1
            and result["fields"] == body["fields"]
        )
    if action == "open":
        return True
    if (
        result.get("operation_id") != command["operation_id"]
        or result.get("revision") != command["revision"]
        or result.get("stamp") != command["stamp"]
        or result["fields"] is not None
    ):
        return False
    if action == "discard":
        return result.get("saved") is None
    saved = result.get("saved") or {}
    return (
        saved.get("version") == 1
        and saved.get("digest") == command["review"]["digest"]
        and saved.get("kind") == "script"
    )


def checked_reply(
    value, workdraft_id: UUID, draft_id: UUID, command: dict[str, Any]
) -> dict[str, Any] | None:
    try:
        if (
            _contract()[1].is_valid(value)
            and value["workdraft_id"] == str(workdraft_id)
            and value["draft_id"] == str(draft_id)
            and value["request_digest"] == manifest_digest(command)
            and _matches(command["action"], value["result"], command, str(draft_id))
        ):
            return value["result"]
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    raise BadGatewayError(code="workshop_editor_invalid")
