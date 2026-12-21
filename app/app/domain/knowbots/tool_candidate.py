"""Author confirmation for an unregistered program, without invented asset IDs."""

from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.knowbots.formal_method import (
    Digest,
    MethodDraftV2,
    Name,
    ProgramExtraction,
    Strict,
    Text,
    ToolProcedure,
    ValueSlot,
)
from app.domain.knowbots.managed_capabilities_generated import (
    AccessRequirement,
    program_entry_key,
    verify_program_caller,
)
from app.domain.knowbots.manual_release import manifest_digest
from app.domain.knowbots.program_binding import (
    editable_ports,
    program_ports,
    verify_ports,
)


class EditProgram(Strict):
    revision: int = Field(strict=True, ge=0)
    draft_id: UUID | None = None
    lookup_operation: UUID | None = None
    command: dict[str, Any]


class ToolBinding(Strict):
    inputs: dict[Name, ValueSlot] = Field(max_length=100)
    outputs: dict[Name, ValueSlot] = Field(min_length=1, max_length=100)
    instructions: Text
    stop_conditions: tuple[Text, ...] = Field(min_length=1, max_length=30)
    entry: Text
    contract_digest: Digest
    program_access: AccessRequirement
    ai_role: Literal["not_required", "executor"]
    program_extraction: ProgramExtraction | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def duty(self):
        if (self.ai_role == "executor") != (self.program_extraction is not None):
            raise ValueError("Check the selected program execution mode")
        if self.program_extraction:
            self.program_extraction.check(self.inputs)
        return self

    def check(self, contract):
        verify_program_caller(
            contract.get("caller_limit"), extraction=self.program_extraction is not None
        )
        alternatives = contract.get("alternatives", ())
        keys = {
            program_entry_key(launch, multiple=bool(alternatives))
            for launch in (contract["entrypoint"], *alternatives)
        }
        if (
            self.entry not in keys
            or self.contract_digest != "sha256:" + manifest_digest(contract)
        ):
            raise ValueError("Check the selected entry and contract")
        verify_ports(
            program_ports(contract["input_schema"], contract["output_schema"]), self
        )

    def procedure(self, saved):
        self.check(saved["program_contract"])
        return dict(
            **self.model_dump(
                mode="json",
                by_alias=True,
                exclude={"contract_digest", "entry", "program_access"},
            ),
            kind="direct",
            max_model_turns=int(self.program_extraction is not None),
            human_role="not_required",
            implementation=dict(
                source=saved["source_id"],
                version=str(saved["version"]),
                digest=saved["digest"],
                kind="registered_script",
                entry=self.entry,
                requirement_ids=[self.program_access.requirement_id],
            ),
        )


class AdoptProgram(Strict):
    revision: int = Field(strict=True, ge=0, le=2147483647)
    draft_id: UUID
    candidate_revision: int = Field(strict=True, ge=1, le=2147483647)
    stamp: str = Field(pattern=r"^[0-9a-f]{64}$")
    digest: Digest
    operation_id: UUID
    trial_id: UUID
    binding: ToolBinding

    def command(self, *, query: bool):
        return dict(
            action="check_adoption" if query else "adopt",
            revision=self.candidate_revision,
            stamp=self.stamp,
            operation_id=str(self.operation_id),
            review=dict(
                trial_id=str(self.trial_id),
                entry=self.binding.entry,
                digest=self.digest,
                tool_revision=self.revision,
                binding_digest="sha256:"
                + manifest_digest(self.binding.model_dump(mode="json", by_alias=True)),
            ),
        )


class ResolveProgram(Strict):
    revision: int = Field(strict=True, ge=0)
    operation_id: UUID
    action: Literal["bind", "release"]


def candidate_ports(candidate, draft: MethodDraftV2):
    contract = candidate["source"]["program_contract"]
    previous = (
        draft.procedure
        if isinstance(draft.procedure, ToolProcedure)
        and "element:procedure" not in draft.unconfirmed_paths
        else None
    )
    try:
        ports = editable_ports(
            program_ports(contract["input_schema"], contract["output_schema"], previous)
        )
    except ValueError:
        ports = None
    return {
        "contract_digest": "sha256:" + manifest_digest(contract),
        "suggested": ports,
    }
