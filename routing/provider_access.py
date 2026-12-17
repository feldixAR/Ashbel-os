"""Typed denial for an unavailable authorized model transport."""


class ProviderAccessBlocked(RuntimeError):
    """No permitted live inference path. Must not be retried or billed."""
