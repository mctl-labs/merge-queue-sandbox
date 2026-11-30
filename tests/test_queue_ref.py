"""Runs queue_ref.py as a subprocess against a local stub API."""
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT = os.environ.get("QR_SCRIPT") or os.path.join(os.path.dirname(__file__), "..", "scripts", "queue_ref.py")
GONE = "gh-readonly-queue/main/pr-1-aaa"
LIVE = "gh-readonly-queue/main/pr-2-bbb"
NOTFOUND = (404, {"message": "Not Found"})


def ok(branch):
    return (200, {"ref": f"refs/heads/{branch}", "object": {"sha": "x"}})


BAD = {
    "403": (403, {"message": "Resource not accessible by integration"}),
    "429": (429, {"message": "API rate limit exceeded"}),
    "500": (500, {"message": "Server Error"}),
    "502-html": (502, "<html>bad gateway</html>"),
    "503": (503, {"message": "Unavailable"}),
    "401": (401, {"message": "Bad credentials"}),
    "200-malformed": (200, "{not json"),
    "200-wrong-shape": (200, []),
    "404-malformed": (404, "<html>nope</html>"),
    "reset": None,
}


def diverged(path):
    return (200, {"status": "diverged"})


class Case(unittest.TestCase):
    def run_script(self, args, routes, ref=None):
        cancels = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, resp):
                if resp is None:
                    self.close_connection = True
                    return
                code, body = resp
                raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                p = self.path
                if "/actions/runs?" in p:
                    status = p.split("status=")[1].split("&")[0]
                    page = int(p.split("&page=")[1])
                    self.reply(routes["list"](status, page))
                elif "/compare/" in p:
                    self.reply(routes.get("cmp", diverged)(p))
                else:
                    self.reply(routes["ref"](p.split("/git/ref/heads/")[1]))

            def do_POST(self):
                cancels.append(self.path)
                self.reply((202, {}))

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        env = dict(os.environ, QR_API=f"http://127.0.0.1:{srv.server_port}", GITHUB_REPOSITORY="o/r",
                   GH_TOKEN="stub", GITHUB_SHA="aaa", QR_INTERVAL="0.05", QR_PASSES="1", QUEUE_REF=ref or "")
        try:
            p = subprocess.run([sys.executable, SCRIPT, *args], env=env, capture_output=True, text=True, timeout=60)
        finally:
            srv.shutdown()
            srv.server_close()
        return p, cancels


def runs_listing(status, page):
    if status != "in_progress":
        return (200, {"workflow_runs": []})
    return (200, {"workflow_runs": [
        {"id": 11, "event": "merge_group", "head_branch": GONE, "name": "v"},
        {"id": 22, "event": "merge_group", "head_branch": LIVE, "name": "v"},
        {"id": 33, "event": "push", "head_branch": "main", "name": "v"}]})


def healthy(branch):
    return NOTFOUND if branch == GONE else ok(branch)


class Reap(Case):
    def test_cancels_only_proven_absent(self):
        p, c = self.run_script(["reap"], {"list": runs_listing, "ref": healthy})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(c, ["/repos/o/r/actions/runs/11/cancel"])

    def test_unreadable_target_ref_cancels_nothing(self):
        for name, resp in BAD.items():
            with self.subTest(name):
                p, c = self.run_script(["reap"], {"list": runs_listing,
                                                  "ref": lambda b: resp if b == GONE else healthy(b)})
                self.assertEqual(c, [], p.stdout)
                self.assertEqual(p.returncode, 2)

    def test_one_unreadable_ref_blocks_every_cancel(self):
        for name, resp in BAD.items():
            with self.subTest(name):
                p, c = self.run_script(["reap"], {"list": runs_listing,
                                                  "ref": lambda b: resp if b == LIVE else healthy(b)})
                self.assertEqual(c, [], p.stdout)

    def test_unreadable_control_cancels_nothing(self):
        for name, resp in list(BAD.items()) + [("404", NOTFOUND)]:
            with self.subTest(name):
                p, c = self.run_script(["reap"], {"list": runs_listing,
                                                  "ref": lambda b: resp if b == "main" else healthy(b)})
                self.assertEqual(c, [], p.stdout)

    def test_unreadable_listing_cancels_nothing(self):
        for name, resp in list(BAD.items()) + [("404", NOTFOUND)]:
            with self.subTest(name):
                p, c = self.run_script(["reap"], {"list": lambda s, n: resp if s == "pending" else runs_listing(s, n),
                                                  "ref": healthy})
                self.assertEqual(c, [], p.stdout)
                self.assertEqual(p.returncode, 2)

    def test_failed_second_page_cancels_nothing(self):
        def listing(status, page):
            if status == "in_progress" and page == 1:
                return (200, {"workflow_runs": [{"id": i, "event": "merge_group", "head_branch": GONE} for i in range(100)]})
            if status == "in_progress":
                return BAD["500"]
            return (200, {"workflow_runs": []})
        p, c = self.run_script(["reap"], {"list": listing, "ref": healthy})
        self.assertEqual(c, [], p.stdout)


class Merged(Case):
    def test_merged_group_is_not_cancelled_or_failed(self):
        for rel in ("ahead", "identical"):
            routes = {"list": runs_listing, "ref": healthy, "cmp": lambda p: (200, {"status": rel})}
            p, c = self.run_script(["reap"], routes)
            self.assertEqual(c, [], p.stdout)
            p, _ = self.run_script(["watch", "0.1"], routes, "refs/heads/" + GONE)
            self.assertEqual(p.returncode, 0, p.stdout)

    def test_unreadable_compare_is_unknown(self):
        for name, resp in list(BAD.items()) + [("404", NOTFOUND)]:
            with self.subTest(name):
                routes = {"list": runs_listing, "ref": healthy, "cmp": lambda p: resp}
                p, c = self.run_script(["reap"], routes)
                self.assertEqual(c, [], p.stdout)
                p, _ = self.run_script(["watch", "0.1"], routes, "refs/heads/" + GONE)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


class Watch(Case):
    def test_present_passes(self):
        p, _ = self.run_script(["watch", "0.1"], {"ref": healthy}, "refs/heads/" + LIVE)
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_proven_absent_fails(self):
        p, _ = self.run_script(["watch", "0.1"], {"ref": healthy}, "refs/heads/" + GONE)
        self.assertEqual(p.returncode, 1, p.stdout)

    def test_unknown_never_fails(self):
        for name, resp in BAD.items():
            with self.subTest(name):
                p, _ = self.run_script(["watch", "0.1"], {"ref": lambda b: resp if b == GONE else healthy(b)},
                                       "refs/heads/" + GONE)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_unknown_control_never_fails(self):
        for name, resp in list(BAD.items()) + [("404", NOTFOUND)]:
            with self.subTest(name):
                p, _ = self.run_script(["watch", "0.1"], {"ref": lambda b: resp if b == "main" else healthy(b)},
                                       "refs/heads/" + GONE)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
