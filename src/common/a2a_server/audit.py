"""The audit trail: one `a2a_audit` log event per request, and one per task decision.

Two events rather than one because they are known at different moments. Who called, from where
and whether they were let in is known when the request arrives (`phase: "request"`); which task
it is, whether it confirms a proposal and who approved it is known only once the message has been
read (`phase: "task"`). Each is written at once, not when the response ends: a confirmed change
can run for half an hour, and the record that it was accepted must not depend on the process
living that long.

Never in an event: API keys, tokens, request bodies, prompts, header values. Caller-supplied
strings (a token's `sub`, an approver, an id) are cut and stripped of control characters, so a
crafted value cannot forge a second log line.
"""

import logging
from datetime import datetime, timezone

import structlog

# Its own level filter, which lets everything through: LOG_LEVEL is how much the process says about itself, and must not
# switch off a record the operator asked for with AGENT_AUDIT_LOG.
logger = structlog.wrap_logger(
    None, wrapper_class=structlog.make_filtering_bound_logger(logging.NOTSET), logger_factory_args=("a2a_audit",)
)

EVENT = "a2a_audit"
_MAX_VALUE = 200


def clean(value):
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    text = "".join(char if char.isprintable() else "?" for char in str(value))
    return text if len(text) <= _MAX_VALUE else text[:_MAX_VALUE] + "..."


class AuditLog:
    def __init__(self, enabled: bool = False):
        self.enabled = enabled

    def emit(self, phase: str, outcome: str, **fields) -> None:
        if not self.enabled:
            return
        try:
            logger.info(
                EVENT,
                time=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                phase=phase,
                outcome=outcome,
                **{name: clean(value) for name, value in fields.items() if value is not None},
            )
        except Exception:  # noqa: BLE001 - an audit line must never fail a request
            pass
