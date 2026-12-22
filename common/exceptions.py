class TaskCanceledException(Exception):
    def __init__(self, msg):
        self.msg = msg


class ArgumentException(Exception):
    def __init__(self, msg):
        self.msg = msg


class NotFoundException(Exception):
    def __init__(self, msg):
        self.msg = msg


class ModelException(Exception):
    """Safe model failure; provider bodies and credentials never form the message."""

    def __init__(self, message: str, *, status_code: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class UnknownToolOutcome(str):
    """Existing tool failure text when the action may already have taken effect.

    Only the current generation needs the distinction. Model history, callbacks
    and wire consumers receive the same text as before.
    """


class ToolError(Exception):
    """A tool failure written for the model to read: its message becomes the result of the call.

    Any other exception out of a tool is an internal failure. The model is told only ``TOOL_FAILED``; the
    exception itself goes to the server log and to whoever builds the Agent. MCP's ``ToolError`` and
    pydantic-ai's ``ToolFailed`` draw the same line by type instead of by reading the message.
    """

    def __init__(self, message: str, *, code: str = "tool_error") -> None:
        super().__init__(message)
        self.code = code


# What the OpenAI Agents SDK tells the model by default: no exception text, and no advice to retry a call
# that may already have had its effect.
TOOL_FAILED = "An error occurred while running the tool."


def tool_failure_text(error: BaseException) -> str:
    """What the model reads when a tool call raised ``error``."""
    return str(error) if isinstance(error, ToolError) else TOOL_FAILED
