#!/usr/bin/env python3
"""Sandbox: queue-ref observation, early-exit gate and reaper.

Rule: "could not observe" is never "observed absent". A merge-queue ref counts
as absent only on a documented 404 "Not Found" AND a successful control read of
the base branch. Everything else is unknown, and unknown never cancels or fails.

  queue_ref.py watch SECONDS   sleep SECONDS; exit 1 if own queue ref is proven gone
  queue_ref.py reap            cancel merge_group runs whose queue ref is proven gone
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("QR_API", "https://api.github.com")
PREFIX = "gh-readonly-queue/main/"


class ReadError(Exception):
    pass


def request(method, path):
    req = urllib.request.Request(
        f"{API}/{path}",
        method=method,
        headers={
            "Authorization": "Bearer " + os.environ.get("GH_TOKEN", ""),
            "Accept": "application/vnd.github+json",
            "User-Agent": "queue-ref-sandbox",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except Exception as e:  # DNS, reset, timeout, truncated body
        return None, repr(e)
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, None


def exact_ref(repo, branch):
    status, body = request("GET", f"repos/{repo}/git/ref/heads/{branch}")
    if status == 200 and isinstance(body, dict) and body.get("ref") == f"refs/heads/{branch}":
        return "present", status
    if status == 404 and isinstance(body, dict) and body.get("message") == "Not Found":
        return "notfound", status
    return "unknown", status


def ref_state(repo, branch):
    state, status = exact_ref(repo, branch)
    if state == "unknown":  # GUARD-UNKNOWN
        return "unknown", status
    if state == "present":
        return "present", status
    control, cstatus = exact_ref(repo, "main")
    if control != "present":  # GUARD-CONTROL
        return "unknown", cstatus
    return "absent", status


def watch(seconds):
    repo = os.environ["GITHUB_REPOSITORY"]
    ref = os.environ.get("QUEUE_REF", "")
    interval = float(os.environ.get("QR_INTERVAL", "20"))
    end = time.monotonic() + seconds
    while True:
        if ref:
            branch = ref.removeprefix("refs/heads/")
            if not branch.startswith(PREFIX):
                print(f"not a queue ref: {ref}; never failing")
            else:
                state, status = ref_state(repo, branch)
                print(f"{time.strftime('%H:%M:%S', time.gmtime())} {branch}: {state} (HTTP {status})", flush=True)
                if state == "absent":
                    print("::error::superseded merge group: queue ref is proven absent")
                    return 1
        left = end - time.monotonic()
        if left <= 0:
            return 0
        time.sleep(min(interval, left))


def list_active(repo):
    runs = {}
    for status in ("queued", "in_progress", "waiting", "pending", "requested"):
        page = 1
        while True:
            code, body = request("GET", f"repos/{repo}/actions/runs?event=merge_group&status={status}&per_page=100&page={page}")
            if code != 200 or not isinstance(body, dict) or not isinstance(body.get("workflow_runs"), list):  # GUARD-LIST
                raise ReadError(f"listing {status} page {page}: HTTP {code}")
            for r in body["workflow_runs"]:
                runs[r["id"]] = r
            if len(body["workflow_runs"]) < 100:
                break
            page += 1
    return list(runs.values())


def reap():
    repo = os.environ["GITHUB_REPOSITORY"]
    try:
        runs = list_active(repo)
    except ReadError as e:
        print(f"UNKNOWN: {e}; cancelling nothing")
        return 2
    states = {}
    for r in runs:
        b = r.get("head_branch") or ""
        if r.get("event") != "merge_group" or not b.startswith(PREFIX):
            continue
        if b not in states:
            states[b] = ref_state(repo, b)
    for r in runs:
        b = r.get("head_branch") or ""
        print(f"run {r['id']} {r.get('name')} {b} -> {states.get(b)}")
    unknown = [b for b, s in states.items() if s[0] == "unknown"]
    if unknown:  # GUARD-ABORT
        print(f"UNKNOWN refs {unknown}; cancelling nothing")
        return 2
    for r in runs:
        b = r.get("head_branch") or ""
        if states.get(b, ("present",))[0] != "present":
            code, body = request("POST", f"repos/{repo}/actions/runs/{r['id']}/cancel")
            print(f"{time.strftime('%H:%M:%S', time.gmtime())} CANCEL run {r['id']} {b}: HTTP {code}")
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "watch":
        sys.exit(watch(float(sys.argv[2])))
    if sys.argv[1] == "reap":
        rc = 0
        passes = int(os.environ.get("QR_PASSES", "1"))
        for i in range(passes):
            if i:
                time.sleep(float(os.environ.get("QR_PASS_GAP", "20")))
            rc = reap()
            sys.stdout.flush()
        sys.exit(rc)
    sys.exit(64)
