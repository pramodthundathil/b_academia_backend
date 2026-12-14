class BusinessError(Exception):
    """A business rule was broken. The message is safe to show to the user."""


class LimitExceeded(BusinessError):
    """An academy reached a limit of its platform plan."""
