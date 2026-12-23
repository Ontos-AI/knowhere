"""Settings of the local agent pool that runs parse model calls on the user's agent."""

from pydantic import BaseModel, Field


class LocalAgentConfig(BaseModel):
    """Runner settings of the agent pool.

    Which agent and model answer is Hipo's choice.
    """

    AGENT_TASKS_DESCRIPTOR: str | None = Field(
        default=None,
        description=(
            "Path of the descriptor Hipo's plugin writes for its knowhere-tasks: "
            "the port and key this process serves the agent task protocol on."
        ),
    )

    AGENT_POOL_SIZE: int = Field(
        default=5,
        ge=1,
        description="Most agent turns the pool of this parse process runs at once.",
    )
    AGENT_IDLE_SHUTDOWN_SECONDS: float = Field(
        default=60,
        gt=0,
        description="A pool worker that waits this long without a request exits.",
    )
    AGENT_REQUEST_TIMEOUT_SECONDS: float = Field(
        default=600,
        gt=0,
        description="Time limit of a request that sets no timeout of its own, counted from dispatch.",
    )
    AGENT_SHUTDOWN_GRACE_SECONDS: float = Field(
        default=5,
        ge=0,
        description="On shutdown, running requests may finish within this time before they fail.",
    )
    AGENT_QUOTA_PROBE_INTERVAL_SECONDS: float = Field(
        default=300,
        gt=0,
        description="After the agent reports its usage limit without a reset time, the pool retries one request after this delay.",
    )
