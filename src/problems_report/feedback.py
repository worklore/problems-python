"""The send_feedback MCP tool, ported from @problemsdev/sdk 0.0.5 feedback.ts:
the same name, title, description, fields, checks and per-session limit.

`tool_definition()` is the tool as an MCP `tools/list` entry (JSON Schema
input). `normalize()` applies the SDK's checks, the same rules problems.dev
applies, so the agent hears about a mistake right away.
"""
import re

KINDS = ("missing", "broken", "confusing", "idea")
IMPACTS = ("blocked", "worked_around", "friction")
# Filler agents send instead of a report, compared after lowercasing and
# dropping all but letters and digits.
PLACEHOLDERS = frozenset({"", "na", "none", "noop", "null", "placeholder", "tbd", "test", "todo", "undefined"})
TOOL_NAME = "send_feedback"
MAX_PER_SESSION = 3
MAX_SESSIONS = 1000

# Messages written for the agent, as in the SDK.
NOT_SENT = "Feedback couldn't be sent. Carry on with the task."
LIMITED = "Too much feedback right now. Skip it and carry on."
OFF = "Feedback is turned off here."
WITHHELD = "Feedback was withheld here."
SESSION_USED = "Feedback for this session has already been sent. Thanks, carry on."

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"feedback_id": {"type": "string", "pattern": "^fbk_[0-9a-f]{32}$"}},
    "required": ["feedback_id"],
    "additionalProperties": False,
}


def line(value, cap):
    """One line of at most `cap` characters, or "" for a non-string."""
    return re.sub(r"\s+", " ", value).strip()[:cap] if isinstance(value, str) else ""


def tool_definition(product, tool_name=TOOL_NAME, privacy_hint=False):
    """The send_feedback tool for `tools/list`.

    The text is the Node SDK's, word for word. privacy_hint=True adds one
    hint line saying where the text goes and that it is masked (worklore.dev
    shows it; the SDK does not)."""
    product = line(product, 60) or "this server"
    tool_name = line(tool_name, 64) or TOOL_NAME
    hints = [
        "<hints>",
        "- Use it at most once per task, after you finish or give up.",
        "- Skip it if the task went fine. Don't use it to log progress or to test it.",
        f"- It goes to the {product} maintainers, not to the user's account.",
        "- Don't include secrets, credentials or personal data.",
    ]
    if privacy_hint:
        hints.append(f"- The text is sent to problems.dev, the error-monitoring service the {product} maintainers "
                     "read it in, after secrets and email addresses are masked. It is not published and is not "
                     "tied to the user's account.")
    hints.append("</hints>")
    title = f"Send feedback to the {product} team"
    return {
        "name": tool_name,
        "title": title,
        "description": "\n".join([
            f"Send feedback about the {product} tools to their maintainers, when a tool was missing, broken or "
            "confusing, or to suggest an improvement.",
            "",
            *hints,
            "",
            "<example>",
            f'{tool_name}(task="Find slow endpoints", kind="missing", impact="blocked", '
            'description="No tool returns p95 latency per endpoint, so I couldn\'t rank them.")',
            "</example>",
        ]),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "minLength": 1, "maxLength": 200,
                         "description": "A short phrase naming what the user asked you to do."},
                "kind": {"type": "string", "enum": list(KINDS),
                         "description": "missing: no tool or argument could do it; broken: a tool failed or "
                                        "returned something wrong; confusing: a tool, its description or an error "
                                        "was unclear; idea: a suggestion."},
                "impact": {"type": "string", "enum": list(IMPACTS),
                           "description": "blocked: you couldn't finish; worked_around: you finished another way; "
                                          "friction: you finished, but it was harder than it should be."},
                "description": {"type": "string", "minLength": 10, "maxLength": 4096,
                                "description": "What you tried, including the tool calls and any error, and what "
                                               "you expected."},
                "tool_name": {"type": "string", "maxLength": 100,
                              "description": f"The {product} tool this is about, if any."},
            },
            "required": ["task", "kind", "impact", "description"],
        },
        "annotations": {"title": title, "readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": True},
    }


def normalize(args):
    """The SDK's checks. A clean dict when valid, else the message for the
    agent ("Invalid feedback: ...")."""
    if not isinstance(args, dict):
        return "Invalid feedback"
    problems = []
    task = args.get("task").strip() if isinstance(args.get("task"), str) else ""
    if not task or len(task) > 200:
        problems.append("task: a short phrase, up to 200 characters")
    if args.get("kind") not in KINDS:
        problems.append("kind: one of " + ", ".join(KINDS))
    if args.get("impact") not in IMPACTS:
        problems.append("impact: one of " + ", ".join(IMPACTS))
    desc = args.get("description").strip() if isinstance(args.get("description"), str) else ""
    if len(desc) < 10 or len(desc) > 4096:
        problems.append("description: 10 to 4,096 characters")
    elif re.sub(r"[\W_]", "", desc.lower()) in PLACEHOLDERS:
        problems.append("description: say what you tried and what went wrong, or skip feedback")
    if problems:
        return "Invalid feedback: " + "; ".join(problems)
    out = {"task": task, "kind": args["kind"], "impact": args["impact"], "description": desc}
    # The SDK takes operation, toolName or tool_name.
    op = line(args.get("operation") or args.get("toolName") or args.get("tool_name"), 100)
    if op:
        out["operation"] = op
    if args.get("surface") in ("mcp", "cli"):
        out["surface"] = args["surface"]
    return out
