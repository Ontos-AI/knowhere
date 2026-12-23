"""Run the parser's model calls on the user's own coding agent.

Hipo's plugin drives the agents; this package keeps
Knowhere's side:

- ``job_scope``: which parse job, if any, sends its model calls to the agent.
- ``port``: the local implementation behind ``call_model``.
- ``pool``: the process's queue of agent turns: cancellation, quota pause,
  reply checks.
- ``host``: the contract between the pool and whoever runs its turns.
- ``task_server``: the claim protocol Hipo's ``knowhere-tasks`` takes turns from.
"""
