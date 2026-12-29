"""Build the editable direct ports from one center version, never from its code."""

import re
from typing import Any

from app.domain.knowbots.formal_method import (
    NAME_PATTERN,
    MethodDraftV2,
    ToolProcedure,
    ValueSlot,
    same_slot_schema,
)
from app.domain.knowbots.formal_method_admission import OperationInterface
from app.domain.knowbots.managed_capabilities_generated import (
    ProgramInterface,
    verify_program_caller,
)


def has_program(draft: MethodDraftV2) -> bool:
    return (
        isinstance(draft.procedure, ToolProcedure)
        and draft.procedure.implementation.kind == "registered_script"
    )


def managed_program_access(draft: MethodDraftV2) -> bool:
    """Never replace a custom permission or one owned by another procedure."""
    proc = draft.procedure
    if not isinstance(proc, ToolProcedure) or not has_program(draft):
        return False
    if len(draft.access_ceiling) != 1:
        return False
    permission = draft.access_ceiling[0]
    return (
        tuple(proc.implementation.requirement_ids) == (permission.requirement_id,)
        and permission.requirement_id == "program-execute"
        and permission.capability_ref == "isolated-script"
        and permission.version == "1"
        and permission.operations == ("execute",)
        and not permission.resources
        and not permission.origin_steps
        and permission.required_when == "always"
        and permission.on_unavailable == "pause"
        and permission.data_transfer.argument_fields == tuple(sorted(proc.inputs))
    )


def _ports(schema: dict[str, Any], current: dict[str, ValueSlot]):
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    # A group constraint cannot be expressed by a set of independent slots.
    if (
        set(schema)
        - {
            "type",
            "properties",
            "required",
            "additionalProperties",
            "description",
            "title",
            "$schema",
            "$comment",
            "examples",
        }
        or not isinstance(properties, dict)
        or len(properties) > 100
        or not isinstance(required, list)
        or not all(isinstance(k, str) and k in properties for k in required)
    ):
        raise ValueError("Review the object-level contract")
    ports = {}
    for name, spec in properties.items():
        if not re.fullmatch(NAME_PATTERN, name) or not isinstance(spec, dict):
            raise ValueError("A direct port needs a stable name and a schema")
        previous = current.get(name)
        if (
            previous
            and previous.required == (name in required)
            and same_slot_schema(previous.schema_, spec)
        ):
            ports[name] = previous
            continue
        domain = {
            "number": "core.scalar.number",
            "integer": "core.scalar.number",
            "string": "core.scalar.text",
            "object": "core.record.object",
        }.get(str(spec.get("type")))
        ports[name] = ValueSlot.model_validate(
            {
                "description": spec.get("description") or spec.get("title") or name,
                "schema": spec,
                "required": name in required,
                "on_missing": "fail" if name in required else "omit",
                "meaning": {"domain_id": domain, "vocab_version": "1"}
                if domain
                else {},
            }
        )
    return ports


def operation_ports(operation: OperationInterface, draft: MethodDraftV2):
    """Never invent a reply from an author's desired delivery."""
    current = draft.procedure
    previous = (
        current
        if isinstance(current, ToolProcedure)
        and current.implementation.matches(operation.source)
        else None
    )
    if operation.output_schema is None:
        raise ValueError("This operation requires a separate result handling rule")
    for schema in (operation.input_schema, operation.output_schema):
        if schema.get("type") != "object" or not isinstance(
            schema.get("additionalProperties", False), bool
        ):
            raise ValueError("Cannot project this operation onto fixed slots")
    ports = program_ports(operation.input_schema, operation.output_schema, previous)
    lookup = operation.source.lookup
    if lookup and not previous:
        for group, key, label in (
            ("inputs", lookup.sends, lookup.input_label),
            ("outputs", lookup.returns, lookup.result_label),
        ):
            if key not in ports[group]:
                raise ValueError("The lookup does not describe these ports")
            ports[group][key] = ports[group][key].model_copy(
                update={"description": label}
            )
    return ports


def direct_ports(program: ProgramInterface, draft: MethodDraftV2 | None = None):
    current = draft.procedure if draft else None
    previous = (
        current
        if isinstance(current, ToolProcedure)
        and current.implementation.kind == "registered_script"
        and current.implementation.source == str(program.source_id)
        and current.implementation.entry == program.entry
        else None
    )
    return program_ports(program.input_schema, program.output_schema, previous)


def program_ports(input_schema, output_schema, previous: ToolProcedure | None = None):
    inputs = _ports(input_schema, previous.inputs if previous else {})
    outputs = _ports(output_schema, previous.outputs if previous else {})
    if not outputs:
        raise ValueError("No named program result")
    return {"inputs": inputs, "outputs": outputs}


def preview(program: ProgramInterface, draft: MethodDraftV2):
    try:
        ports = direct_ports(program, draft)
    except ValueError:
        suggested = None
    else:
        suggested = editable_ports(ports)
    return {**program.model_dump(mode="json"), "suggested": suggested}


def editable_ports(ports):
    return {
        group: {
            name: slot.model_dump(mode="json", by_alias=True)
            for name, slot in slots.items()
        }
        for group, slots in ports.items()
    }


def verify_direct_ports(program: ProgramInterface, procedure: dict):
    selected = ToolProcedure.model_validate(procedure)
    verify_program_caller(
        program.caller_limit, extraction=selected.program_extraction is not None
    )
    verify_ports(direct_ports(program), selected)


def verify_ports(ports, selected):
    for group, expected in ports.items():
        actual = getattr(selected, group)
        if actual.keys() != expected.keys() or any(
            slot.required != actual[key].required
            or not same_slot_schema(slot.schema_, actual[key].schema_)
            for key, slot in expected.items()
        ):
            raise ValueError("The program interface changed")
