"""Each MCP call must use its own connection's GitHub token and board, never another user's.

The MCP server used to write the session's GitHub token (and the call's board) into os.environ,
which every connection in the process shares: with two connections open, a call on the first
could reach GitHub with the second one's token. These tests pin the fix (context variables, see
github_project_crud.use_settings and oauth.context).
"""
from __future__ import annotations

import asyncio
import contextvars
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import AsyncExitStack
from pathlib import Path
from unittest import mock

from scripts import github_project_crud as crud

ROOT = Path(__file__).resolve().parent.parent


class UseSettingsTest(unittest.TestCase):
    def test_settings_and_cache_stay_in_their_context(self):
        seen = {}

        def request(name, token, owner):
            crud.use_settings(GITHUB_TOKEN=token, GITHUB_OWNER=owner, GITHUB_OWNER_TYPE="org",
                              GITHUB_PROJECT_NUMBER=1)
            crud._active_cache()["project_id"] = f"PVT_{owner}"
            seen[name] = (
                crud.env("GITHUB_TOKEN"),
                crud.env("GITHUB_OWNER"),
                crud._active_cache()["project_id"],
            )

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "process-token"}, clear=True):
            contextvars.copy_context().run(request, "a", "token-a", "owner-a")
            contextvars.copy_context().run(request, "b", "token-b", "owner-b")
            self.assertEqual(seen["a"], ("token-a", "owner-a", "PVT_owner-a"))
            self.assertEqual(seen["b"], ("token-b", "owner-b", "PVT_owner-b"))
            # Outside those contexts: the process environment and the module cache, untouched.
            self.assertEqual(crud.env("GITHUB_TOKEN"), "process-token")
            self.assertNotIn("project_id", crud._active_cache())
            self.assertNotIn("GITHUB_OWNER", os.environ)

    def test_a_setting_given_empty_never_falls_back_to_the_environment(self):
        def request():
            crud.use_settings(GITHUB_TOKEN=None)
            with self.assertRaises(crud.ProjectCrudError):
                crud.env("GITHUB_TOKEN")

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "process-token"}, clear=True):
            contextvars.copy_context().run(request)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeGitHub(http.server.BaseHTTPRequestHandler):
    """Records each GraphQL call's Authorization header and owner ($login); answers 401."""

    calls: list[tuple[str, str]] = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        owner = (body.get("variables") or {}).get("login", "")
        type(self).calls.append((self.headers.get("Authorization", ""), owner))
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"message":"Bad credentials"}')

    def log_message(self, *args):
        pass


try:
    from mcp import ClientSession
    from mcp.client.sse import sse_client
except ImportError:  # the CLI-only install has no mcp
    ClientSession = None


@unittest.skipIf(ClientSession is None, "mcp not installed (pip install -e '.[oauth]')")
class TwoConnectionsTest(unittest.TestCase):
    """A real server (--transport sse --oauth), two concurrent connections with different tokens."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db = os.path.join(self.tmp.name, "oauth.db")
        env = {**os.environ, "OAUTH_DB_PATH": db, "PYTHONPATH": str(ROOT)}
        make = (
            "from oauth import models; models.init_db(); "
            "print(models.create_access_token('c', 'alice', 'mcp', github_token='gh-alice')[0]); "
            "print(models.create_access_token('c', 'bob', 'mcp', github_token='gh-bob')[0])"
        )
        out = subprocess.run([sys.executable, "-c", make], env=env, cwd=ROOT, check=True,
                             capture_output=True, text=True).stdout.split()
        self.alice, self.bob = out

        _FakeGitHub.calls = []
        self.github = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeGitHub)
        threading.Thread(target=self.github.serve_forever, daemon=True).start()

        self.port = _free_port()
        env.update({
            "GITHUB_API_URL": f"http://127.0.0.1:{self.github.server_port}/graphql",
            "GITHUB_TOKEN": "gh-process-environment",  # must never be used with --oauth
        })
        self.server = subprocess.Popen(
            [sys.executable, "scripts/mcp_server.py", "--transport", "sse", "--oauth",
             "--host", "127.0.0.1", "--port", str(self.port)],
            env=env, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        url = f"http://127.0.0.1:{self.port}/.well-known/oauth-protected-resource"
        for _ in range(100):
            try:
                urllib.request.urlopen(url, timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            self.fail("MCP server did not start")

    def tearDown(self):
        self.server.terminate()
        self.server.wait(timeout=10)
        self.github.shutdown()
        self.tmp.cleanup()

    def test_each_call_uses_its_own_connections_token_and_board(self):
        async def scenario():
            async with AsyncExitStack() as stack:
                sessions = {}
                for name, token in (("alice", self.alice), ("bob", self.bob)):
                    read, write = await stack.enter_async_context(sse_client(
                        f"http://127.0.0.1:{self.port}/sse",
                        headers={"Authorization": f"Bearer {token}"},
                    ))
                    session = await stack.enter_async_context(ClientSession(read, write))
                    await session.initialize()
                    sessions[name] = session
                # Both connections open; bob connected last.
                for name in ("alice", "bob", "alice"):
                    result = await sessions[name].call_tool("list_project_items", {
                        "owner": f"org-{name}", "owner_type": "org", "project_number": 1})
                    self.assertIn("HTTP 401", result.content[0].text)

        asyncio.run(scenario())
        self.assertEqual(_FakeGitHub.calls, [
            ("Bearer gh-alice", "org-alice"),
            ("Bearer gh-bob", "org-bob"),
            ("Bearer gh-alice", "org-alice"),
        ])


if __name__ == "__main__":
    unittest.main()
