"""Errors raised by the splitting engine."""


class SplitError(ValueError):
    """The input can't be split as configured. Safe to show to the user.

    ``field`` names the request field at fault (``payers``, ``participants`` or
    ``amount_minor``) and ``code`` is the API error code.
    """

    def __init__(self, field: str, message: str, *, code: str = "invalid_split") -> None:
        super().__init__(message)
        self.field = field
        self.message = message
        self.code = code


class SplitInvariantError(RuntimeError):
    """A calculated result broke a financial invariant (a bug, never user error).

    Raised instead of returning a wrong result; the transaction is rolled back
    and nothing is saved.
    """
