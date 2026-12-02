# problemsdev-report

Report MCP tool-call outcomes and agent feedback to [problems.dev](https://problems.dev) from a Python MCP server.

This is an unofficial community port of the Node SDK [`@problemsdev/sdk`](https://www.npmjs.com/package/@problemsdev/sdk) 0.0.6 (MIT). It sends the same wire format, adds the same `send_feedback` tool, and applies the same checks and secret masking. It is not affiliated with or endorsed by problems.dev.

It was first used in production by the MCP server of [worklore.dev](https://worklore.dev).

- Python 3.10 or newer.
- Standard library only. No required dependencies.
- Works with any MCP framework, or none.

## Install

```bash
pip install git+https://github.com/worklore/problems-python
```

The import name is `problems_report`.

## Quick start

The official [`mcp`](https://pypi.org/project/mcp/) Python SDK 2.x is used here only as an example. This package does not depend on it. In `mcp` 1.x the class is `FastMCP`, from `mcp.server.fastmcp`.

```python
from mcp.server.mcpserver import MCPServer
from problems_report import Reporter

# Reads PROBLEMS_PUBLIC_KEY (pb_pub_...). Without a key, it does nothing.
reporter = Reporter(tools={"search"}, product="Acme").start()
mcp = MCPServer("acme", instructions=reporter.instructions())

@mcp.tool()
@reporter.track("search")
def search(query: str) -> str:
    return f"results for {query}"

mcp.run()
```

`start()` flushes from a background thread every 2 seconds, and once more when the process exits.

### Add the send_feedback tool

The tool lets an agent tell you when a tool was missing, broken or confusing.

```python
from typing import Literal
from mcp.server.mcpserver.exceptions import ToolError

@mcp.tool(name="send_feedback", description=reporter.feedback_tool()["description"])
def send_feedback(task: str, kind: Literal["missing", "broken", "confusing", "idea"],
                  impact: Literal["blocked", "worked_around", "friction"],
                  description: str, tool_name: str = "") -> str:
    res = reporter.handle_feedback(dict(task=task, kind=kind, impact=impact,
                                        description=description, tool_name=tool_name))
    if res.get("isError"):
        raise ToolError(res["content"][0]["text"])  # the agent reads this message
    return res["content"][0]["text"]                # {"feedback_id": "fbk_..."}
```

Raise `ToolError` here. The SDK hides the text of any other exception from the agent.

`MCPServer` builds the input schema from the function signature. If your server builds its own `tools/list` (a low-level server, or plain JSON-RPC), list `reporter.feedback_tool()` as it is. It is the Node SDK's tool definition word for word, as JSON Schema. Then answer calls with `reporter.handle_feedback(arguments, session=session_id)`. It returns the `CallToolResult` dict and allows 3 items per session.

## The API

```python
Reporter(key=None, *, tools, product="this server", error_detail=True, enabled=True,
         send=None, before_send=None, before_feedback=None, is_test=None,
         feedback_tool_name="send_feedback", privacy_hint=False, max_per_session=3,
         endpoint="https://api.problems.dev/v1/events", timeout=5.0)
```

| Call | What it does |
|---|---|
| `record(tool, ok, error=None, *, meta=None, client=None, user_agent=None, test=False)` | Queue one outcome. `error` is text or an exception. The keyword arguments are optional request context: see [Test calls and client names](#test-calls-and-client-names). Never raises. |
| `record_result(tool, result, **context)` | Queue the outcome from an MCP result or JSON-RPC response. `isError` counts as an error. Takes the same context. |
| `@track(name)` | Decorator for sync or async tool functions. Records the outcome and re-raises exceptions. |
| `flush()` | Send what is queued, now, in batches of 50. Returns a `FlushResult`. |
| `start(interval=2.0)` / `close()` | Background flush thread for long-running servers. |
| `build_batch()` | Take up to 50 events off the queue as a plain JSON payload. No network. |
| `feedback_tool()` | The `send_feedback` tool definition for `tools/list`. |
| `handle_feedback(arguments, session="")` | The tool handler. Returns a `CallToolResult` dict. |
| `send_feedback(args)` | Check, mask and send one item. Returns `{"status": "sent", "feedback_id": ...}` or a status and a message for the agent. |
| `instructions()` | A sentence for your server instructions that points agents to the tool. |
| `nudge()` | A line to add to unexpected tool errors. Empty when reporting is off. |

Module functions: `deliver(payload, key)` sends one payload and raises `Retry` on a retryable failure. `scrub(text)` is the masking that every outgoing text goes through. `error_text(result)` reads the error out of an MCP result.

`tools` is required on purpose. A tool name that is not in the set is sent as `"unknown"`, so a caller's typo or probe never leaves your server. Pass `tools=None` to send any name, masked and cut to 100 characters, as the Node SDK does.

## Test calls and client names

Deploy checks and CI runs call your tools on purpose, and some of those calls fail on purpose. Mark them as tests instead of turning reporting off: they are still sent, with `test: true`, so your tests check what really runs, and problems.dev keeps them out of problems and only counts them in the overview. The three ways are the Node SDK's (0.0.6+, see [problems.dev/docs/configuration#test-calls](https://problems.dev/docs/configuration#test-calls)):

- `PROBLEMS_TEST=1` marks every call the process records.
- A caller marks its own call with `_meta: {"problems.dev/test": true}`. Pass the request's `_meta` dict as `meta=`.
- An `is_test` rule. It gets `{"surface", "operation"}` plus `"client"` and `"user_agent"` when you passed them, and returns `True` for a test:

```python
reporter = Reporter(tools=TOOLS, is_test=lambda call: (call.get("user_agent") or "").startswith("acme-deploy-check"))

reporter.record_result("search", result, meta=request_meta, user_agent=headers.get("user-agent"))
```

`record(..., test=True)` marks one call directly. An exception in `is_test` drops the event.

The client's name and version go with each event when you know them: from the request's `_meta` `"io.modelcontextprotocol/clientInfo"` (every request carries it from MCP protocol revision 2026-07-28), or `client=` (a dict or the `clientInfo` from `initialize`). Only `name` and `version` are sent, cut to 100 and 50 characters, never `title`. The User-Agent is only shown to `is_test` and is never sent.

## What leaves your server

Per tool call, one event:

```json
{"id": "6f1c...", "timestamp": "2026-11-30T12:00:00.000Z", "surface": "mcp",
 "operation": "search", "outcome": "error",
 "error": {"message": "ValueError: query is empty"}}
```

- `id` is a random UUID, and `timestamp` is the time of the call.
- `operation` is the tool name, only if it is in `tools`. Otherwise it is `"unknown"`.
- `test` is there only for a test call, and `client` only when the client's name is known (see above).
- `error` is there only for a failed call. It is the error text (or the exception type and message), masked, then cut to 500 characters. There is never a stack trace.

Events go in batches to `POST https://api.problems.dev/v1/events` as `{"version": 1, "sdkVersion": "0.0.6", "events": [...]}`, with the header `x-problems-key: pb_pub_...`.

Per `send_feedback` call: `task`, `kind`, `impact`, `description`, `operation` (the tool it is about) and `surface`. The text fields are masked the same way. They go to `POST https://api.problems.dev/v1/feedback` with an `idempotency-key` header.

Masking replaces these with `[REDACTED]`:

- the Node SDK's patterns: bearer tokens, JWTs, `sk-` and `sk-ant-` keys, Stripe keys and webhook secrets, GitHub tokens, AWS access key ids, Google API keys, Slack tokens, PEM private keys, passwords in URLs, and `password=`, `secret:`, `api_key=`, `token=` style values;
- a few broader patterns: `ASIA` keys, `aws_secret_access_key`, Telegram bot tokens, `auth_token` and `client_secret` values;
- email addresses.

Masking is not a complete filter for personal data. Use `before_send` and `before_feedback` for anything specific to your product.

Tool arguments, tool results, the user or caller identity, tokens, sessions and stack traces are never sent. The requests come from your server, so problems.dev sees your server's IP address, not your user's.

The `User-Agent` is `problemsdev-report-python/<version> (wire format 0.0.6)`.

## Switches

| Environment variable | Effect |
|---|---|
| `PROBLEMS_PUBLIC_KEY` | The public ingest key, used when `key` is not passed. |
| `PROBLEMS_REPORTING=off` (or `false`, `0`) | Nothing is recorded or sent. Same as the Node SDK. |
| `DO_NOT_TRACK=1` (or `true`, `yes`) | Nothing is recorded or sent. Same as the Node SDK. |
| `PROBLEMS_TEST=1` (or `true`, `yes`) | Every call is sent marked as a test. Same as the Node SDK. |
| `PROBLEMS_ERROR_DETAIL=off` | Errors are counted without their text. Not in the Node SDK. |

The switches are read on every call, so you can change them without a restart. When reporting is off, `send_feedback` answers "Feedback is turned off here." and `nudge()` is empty.

## Retries

- A network error, HTTP 429 or a 5xx is retryable. `flush()` keeps those events queued and returns `retryable=True`. Each event is tried at most 3 times, as in the Node SDK.
- Any other 4xx is permanent. The batch is dropped.
- `deliver()` raises `Retry` for a retryable failure and returns the status otherwise.
- Event ids and the feedback idempotency key make a resend count once.
- Feedback sent directly is retried once on a network error or 5xx, with the same id. A 429 tells the agent to skip it and carry on.

The queue holds at most 1,000 events. A full queue drops new events and counts them in `FlushResult.dropped`.

## Serverless

A serverless function can freeze right after it answers, so a background thread can lose events. Two options:

1. Call `reporter.flush()` before you return. This waits for problems.dev, so it adds latency.
2. Hand the payload to something that keeps it, and send it from there. This is what worklore.dev does.

The `send` argument is the hand-off. It takes a payload dict and returns `True` when the payload was accepted. With it, the API process never talks to problems.dev and needs no key. `build_batch()` gives you the same payload if you would rather push it to your own queue.

### Example: AWS Lambda async invoke

The API function hands each batch to a second "reporter" function with an asynchronous invoke. It waits only for AWS to accept the payload. Lambda stores the payload and retries the reporter if it fails.

```python
# API function
import json
import boto3
from botocore.config import Config
from problems_report import Reporter

lam = boto3.client("lambda", config=Config(connect_timeout=1, read_timeout=2,
                                           retries={"max_attempts": 1}))

def hand_off(payload):
    r = lam.invoke(FunctionName="acme-problems-reporter", InvocationType="Event",
                   Payload=json.dumps(payload).encode())
    return r["StatusCode"] == 202

reporter = Reporter(tools=TOOL_NAMES, product="Acme", send=hand_off)

def handler(event, context):
    response = handle_mcp_request(event)   # call reporter.record_result(...) per tools/call
    reporter.flush()                       # one invoke per batch, never waits for problems.dev
    return response
```

```python
# Reporter function: the only code that holds the key
import os
from problems_report import deliver

def handler(event, context):
    # Raises Retry on a network error, 429 or 5xx, so Lambda retries the event.
    return {"status": deliver(event, key=os.environ["PROBLEMS_PUBLIC_KEY"])}
```

Feedback works the same way. `handle_feedback` hands `{"kind": "feedback", "id": ..., "feedback": {...}}` to `send`, returns the feedback id to the agent at once, and `deliver` uses that id as the idempotency key.

Set the async retry count on the reporter function (for example 2) and give the API function permission to invoke it.

## Differences from the Node SDK

- No automatic wrapping of a server object. Use `track`, `record` or `record_result`. `track` cannot see the request, so pass `meta`, `client` and `user_agent` through `record` or `record_result` when you need test marks or client names per call.
- No CLI command reporting, no `checkStatus` lookup, and no coding-agent detection.
- Feedback does not send the MCP client's name and version.
- Error text is cut to 500 characters, not 2,000, and the stack is never sent.
- Tool names outside `tools` are sent as `"unknown"`.
- A few extra masking patterns, and the `PROBLEMS_ERROR_DETAIL` switch.
- `privacy_hint=True` adds one line to the tool description that says the text goes to problems.dev after masking. It is off by default, so the default description matches the Node SDK.

## Development

```bash
pip install -e ".[test]"
pytest
```

The tests never touch the network.

## License

MIT. See [LICENSE](LICENSE). The NOTICE section there credits `@problemsdev/sdk`, whose wire format this package follows.
