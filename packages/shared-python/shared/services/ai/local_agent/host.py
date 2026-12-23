"""The contract between the pool and whoever runs its agent turns.

Hipo's plugin drives the user's agents: the pool hands each turn to an
``AgentRunner`` (``task_server``, which Hipo's ``knowhere-tasks`` claims
turns from) and gets back the agent's final text or one of the failures
below, so the pool applies one policy whichever agent answered.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from shared.services.ai.model_call import ModelImage
from shared.services.ai.openai_compatible_client_sync import LLMUsage

AgentPart = str | ModelImage


class Deadline:
    """A monotonic time limit."""

    def __init__(self, seconds: float) -> None:
        self._at = time.monotonic() + seconds

    def remaining(self) -> float:
        return self._at - time.monotonic()


@dataclass(frozen=True)
class AgentTurn:
    """The agent's final text for one turn, its token usage and the model that answered."""

    text: str
    usage: LLMUsage
    model: str | None


class AgentRunner(Protocol):
    """Runs turns on the user's own agent."""

    def run(
        self,
        parts: Sequence[AgentPart],
        output_schema: Mapping[str, Any] | None,
        deadline: Deadline,
    ) -> AgentTurn:
        """Run one self-contained turn and wait for its final reply.

        ``output_schema`` is the turn's own schema, for an agent that takes
        one per turn; the parts already ask for it in text.
        """
        ...

    def close(self) -> None:
        """Stop taking turns; turns still waiting fail."""
        ...


class AgentHostError(Exception):
    """The agent failed in a way that ends the request."""


class AgentUnavailableError(AgentHostError):
    """No agent can answer, this request or the next ones, until the user or Hipo acts."""


class AgentSignInError(AgentUnavailableError):
    """The agent is not signed in with a subscription, or would use an API key."""


class AgentCrashedError(AgentHostError):
    """The agent exited or stopped answering in the middle of a turn."""


class AgentTimeoutError(AgentHostError):
    """The turn ran past its deadline."""


class AgentReplyError(AgentHostError):
    """The agent finished the turn with an error result."""


class AgentQuotaExhaustedError(Exception):
    """The subscription's usage limit is reached; nothing failed, the request waits.

    ``resets_at`` is the wall-clock epoch second the agent reports, or None.
    """

    def __init__(self, resets_at: float | None) -> None:
        super().__init__("agent usage limit reached")
        self.resets_at = resets_at
