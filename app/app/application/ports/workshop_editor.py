"""One open program candidate per working tool. Source bytes stay in KnowBench."""

from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID

State = Literal[
    "editing", "registering", "registered", "bound", "discarded", "released"
]


@dataclass(frozen=True)
class ToolCandidate:
    draft_id: UUID
    workdraft_id: UUID
    state: State = "editing"
    operation_id: UUID | None = None
    intent: dict[str, Any] | None = None
    registered: dict[str, Any] | None = None
    bound_revision: int | None = None


class ToolCandidates(Protocol):
    async def tool_candidate(
        self, workdraft_id: UUID, *, operation: UUID | None = None
    ) -> ToolCandidate | None: ...

    async def save_tool_candidate(
        self, row: ToolCandidate, *, previous: State | None
    ) -> None: ...


class EditorClient(Protocol):
    async def originals(self, after: UUID | None) -> dict[str, Any]: ...

    async def request(
        self, workdraft_id: UUID, draft_id: UUID, command: dict[str, Any]
    ) -> dict[str, Any] | None: ...
