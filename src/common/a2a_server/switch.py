"""The operator's switch for changes: off, and every confirmation is refused before anything runs.

It refuses confirmations (`confirm_pending_action`) and nothing else: what a run does without a
confirmation is not stopped by it. The k8s kind changes its cluster only on a confirmation, so for
that kind it stops every write while reads and new proposals keep working. Two
inputs, both of which must allow writes: `AGENT_WRITES_ENABLED` (needs a restart to change) and
the file at `AGENT_WRITES_SWITCH_FILE`, a mounted ConfigMap key read on every confirmation, so
flipping it takes effect as soon as the kubelet has synced the mount, with no restart.

A file that is configured but missing, unreadable or holding anything other than a yes or a no
counts as off: the switch exists for the moment something is wrong, and that is not the moment to
guess.
"""

_ON = frozenset({"true", "1", "yes", "on", "enabled"})
_OFF = frozenset({"false", "0", "no", "off", "disabled"})


class WritesSwitch:
    def __init__(self, enabled: bool = True, path: str = ""):
        self.enabled = enabled
        self.path = path

    def state(self) -> tuple[bool, str]:
        """Whether writes are allowed, and the reason code when they are not."""
        if not self.enabled:
            return False, "disabled_by_setting"
        if not self.path:
            return True, ""
        try:
            with open(self.path, encoding="utf-8") as handle:
                value = handle.read(64).strip().lower()
        except (OSError, UnicodeDecodeError):
            return False, "switch_file_unreadable"
        if value in _ON:
            return True, ""
        if value in _OFF:
            return False, "disabled_by_switch_file"
        return False, "switch_file_invalid"
