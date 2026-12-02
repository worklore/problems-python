"""Report MCP tool-call outcomes and agent feedback to problems.dev.

An unofficial Python port of @problemsdev/sdk 0.0.6 (MIT). Standard library
only. Not affiliated with or endorsed by problems.dev.
"""
from ._version import __version__
from .feedback import KINDS, IMPACTS, OUTPUT_SCHEMA as FEEDBACK_OUTPUT_SCHEMA, normalize as normalize_feedback, \
    tool_definition as feedback_tool_definition
from .mask import redact, scrub
from .reporter import CLIENT_META, TEST_META, FlushResult, Reporter, agent_info, error_text
from .transport import ENDPOINT, SDK_VERSION, Retry, deliver, opted_out, valid_key

__all__ = [
    "__version__", "Reporter", "FlushResult", "Retry", "deliver", "error_text", "scrub", "redact",
    "opted_out", "valid_key", "feedback_tool_definition", "normalize_feedback", "FEEDBACK_OUTPUT_SCHEMA",
    "KINDS", "IMPACTS", "ENDPOINT", "SDK_VERSION", "agent_info", "TEST_META", "CLIENT_META",
]
