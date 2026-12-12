from contextvars import ContextVar

from gevent.event import Event

from shared.services.jobs.parsing_error import ParsingOwnerError

lost_parse_ownership: ContextVar[Event | None] = ContextVar("lost_parse_ownership", default=None)


def check_parse_ownership() -> None:
    lost = lost_parse_ownership.get()
    if lost is not None and lost.is_set():
        raise ParsingOwnerError("Parsing lease renewal rejected")
