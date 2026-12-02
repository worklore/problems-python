"""Shared fakes. No test touches the network: the opener is patched."""
import io
import json
import os
import urllib.error
from unittest import mock

KEY = "pb_pub_" + "0123456789abcdef" * 3  # fake: pb_pub_ + 48 hex
ENV_KEYS = ("PROBLEMS_PUBLIC_KEY", "PROBLEMS_REPORTING", "DO_NOT_TRACK", "PROBLEMS_ERROR_DETAIL", "PROBLEMS_TEST")


def env(**extra):
    """os.environ without this package's switches, plus `extra`."""
    e = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    e.update(extra)
    return mock.patch.dict(os.environ, e, clear=True)


class Resp:
    def __init__(self, status=202, body=None):
        self.status = status
        self._body = json.dumps(body).encode() if body is not None else b""

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(status, body=None, headers=None):
    raw = json.dumps(body).encode() if body is not None else b""
    return urllib.error.HTTPError("https://api.problems.dev/x", status, "err", headers or {}, io.BytesIO(raw))


def opener(*results):
    """Patch the transport's opener. Each result is a status (int), an
    exception, or a Resp; the last one repeats."""
    seq = list(results)

    def fake(req, timeout=None):
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, BaseException):
            raise r
        if isinstance(r, int):
            if r >= 300:
                raise http_error(r)
            return Resp(r)
        return r
    return mock.patch("problems_report.transport._opener.open", side_effect=fake)


def requests(open_mock):
    return [c.args[0] for c in open_mock.call_args_list]
