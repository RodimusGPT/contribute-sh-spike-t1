#!/usr/bin/env python3
"""Serialized comment-ledger reconciler for Spike T1c.

Drains all issue comments since (last_reconciled_at - 5m) ordered strictly by (created_at, id),
verifies issue_body_hash on /ready and /claim, enforces single deterministic winner per issue,
appends immutable events to ledger.ndjson, and deterministically reduces ledger.json.
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path


def normalize_body(text: str) -> str:
    if not text:
        return ""
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def hash_body(text: str) -> str:
    return hashlib.sha256(normalize_body(text).encode("utf-8")).hexdigest()


def gh_request(method: str, path: str, token: str, payload: dict | None = None) -> tuple[int, dict | list, dict]:
    url = path if path.startswith("https://") else f"https://api.github.com/{path.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": f"Bearer {token}",
        "User-Agent": "contribute-sh-spike-t1-ledger",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers.items())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API {method} {path} failed: HTTP {e.code}: {raw[:300]}") from e


def fetch_comments_since(repo: str, since_iso: str, token: str) -> list[dict]:
    comments: list[dict] = []
    url = f"https://api.github.com/repos/{repo}/issues/comments?since={since_iso}&per_page=100"
    while url:
        _, data, headers = gh_request("GET", url, token)
        if isinstance(data, list):
            comments.extend(data)
        next_url = None
        link = headers.get("Link") or headers.get("link") or ""
        for part in link.split(","):
            if 'rel="next"' in part:
                m = re.search(r"<([^>]+)>", part)
                if m:
                    next_url = m.group(1)
        url = next_url
    return comments


def parse_command(body: str) -> tuple[str | None, str]:
    if not body:
        return None, ""
    first = body.strip().splitlines()[0].strip()
    if first.startswith("[ledger]"):
        return None, ""
    m = re.match(r"^/(ready|claim|unclaim)\b(?:\s+(.*))?$", first)
    if not m:
        return None, ""
    return m.group(1), (m.group(2) or "").strip()


def load_ndjson(path: Path) -> list[dict]:
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            events.append(json.loads(s))
    return events


def reduce_events(events: list[dict], stewards: list[str], reconciled_at: str) -> dict:
    issues: dict[str, dict] = {}
    seen_comment_ids: list[int] = []

    for ev in events:
        cid = ev.get("comment_id")
        if cid is not None:
            seen_comment_ids.append(cid)
        etype = ev.get("type")
        inum = ev.get("issue_number")
        if inum is None:
            continue
        ikey = str(inum)
        ist = issues.setdefault(
            ikey,
            {
                "issue_number": inum,
                "github_issue_id": ev.get("github_issue_id"),
                "status": "open",
                "ready_body_hash": None,
                "active_claim": None,
                "claim_attempts": [],
            },
        )
        if ev.get("github_issue_id"):
            ist["github_issue_id"] = ev["github_issue_id"]

        if etype == "issue_ready":
            ist["status"] = "ready"
            ist["ready_body_hash"] = ev["issue_body_hash"]
            ist["ready_comment_id"] = cid
            ist["active_claim"] = None
        elif etype == "claim_accepted":
            ist["status"] = "claimed"
            ist["active_claim"] = {
                "comment_id": cid,
                "created_at": ev["created_at"],
                "actor_login": ev["actor_login"],
                "actor_id": ev["actor_id"],
                "tag": ev.get("tag", ""),
                "issue_body_hash": ev["issue_body_hash"],
            }
            ist["claim_attempts"].append(
                {
                    "comment_id": cid,
                    "created_at": ev["created_at"],
                    "actor_login": ev["actor_login"],
                    "tag": ev.get("tag", ""),
                    "outcome": "accepted",
                    "reason": "WINNER",
                }
            )
        elif etype == "claim_refused":
            ist["claim_attempts"].append(
                {
                    "comment_id": cid,
                    "created_at": ev["created_at"],
                    "actor_login": ev["actor_login"],
                    "tag": ev.get("tag", ""),
                    "outcome": "refused",
                    "reason": ev.get("reason", "UNKNOWN"),
                }
            )
        elif etype == "claim_released":
            ist["status"] = "ready"
            ist["active_claim"] = None

    return {
        "schema_version": 1,
        "stewards": sorted(set(stewards)),
        "last_reconciled_at": reconciled_at,
        "events_count": len(events),
        "seen_comment_ids": sorted(set(seen_comment_ids)),
        "issues": issues,
    }


def post_comment(repo: str, issue_number: int, body: str, token: str) -> None:
    gh_request("POST", f"repos/{repo}/issues/{issue_number}/comments", token, {"body": body})


def add_label(repo: str, issue_number: int, label: str, token: str) -> None:
    try:
        gh_request("POST", f"repos/{repo}/issues/{issue_number}/labels", token, {"labels": [label]})
    except RuntimeError as e:
        print(f"[reconcile] warning adding label {label} to #{issue_number}: {e}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ledger-dir", required=True)
    parser.add_argument("--run-id", default="")
    args = parser.parse_args()

    token = os.environ["GITHUB_TOKEN"]
    ledger_dir = Path(args.ledger_dir)
    ndjson_path = ledger_dir / "ledger.ndjson"
    json_path = ledger_dir / "ledger.json"

    events = load_ndjson(ndjson_path)
    existing_state = json.loads(json_path.read_text(encoding="utf-8")) if json_path.exists() else {}
    stewards = existing_state.get("stewards", ["RodimusGPT"])
    now = dt.datetime.now(dt.timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    prev_reconciled = existing_state.get("last_reconciled_at")
    if prev_reconciled:
        prev_dt = dt.datetime.fromisoformat(prev_reconciled.replace("Z", "+00:00"))
        since_dt = prev_dt - dt.timedelta(minutes=5)
        since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        since_iso = "2026-01-01T00:00:00Z"

    # Reconstruct current state strictly from ledger.ndjson
    state = reduce_events(events, stewards, now_iso)
    seen_ids = set(state["seen_comment_ids"])

    comments = fetch_comments_since(args.repo, since_iso, token)
    pending = []
    for c in comments:
        cid = c["id"]
        if cid in seen_ids:
            continue
        user = c.get("user") or {}
        if user.get("type") == "Bot":
            continue
        cmd, tag = parse_command(c.get("body") or "")
        if not cmd:
            continue
        # Extract issue number from issue_url
        m = re.search(r"/issues/(\d+)$", c.get("issue_url", ""))
        if not m:
            continue
        pending.append((c["created_at"], cid, int(m.group(1)), cmd, tag, user))

    # Strict deterministic ordering: (created_at ASC, comment_id ASC)
    pending.sort(key=lambda x: (x[0], x[1]))
    print(f"[reconcile] since={since_iso} fetched={len(comments)} new_commands={len(pending)} run_id={args.run_id}")

    new_events: list[dict] = []
    issue_cache: dict[int, dict] = {}

    for created_at, cid, inum, cmd, tag, user in pending:
        # Always fetch fresh live issue body to detect silent edits post-/ready
        _, live_issue, _ = gh_request("GET", f"repos/{args.repo}/issues/{inum}", token)
        issue_cache[inum] = live_issue
        live_hash = hash_body(live_issue.get("body") or "")
        github_issue_id = live_issue["id"]
        actor_login = user.get("login", "")
        actor_id = user.get("id", 0)

        ist = state["issues"].get(str(inum))

        if cmd == "ready":
            ev = {
                "type": "issue_ready",
                "issue_number": inum,
                "github_issue_id": github_issue_id,
                "comment_id": cid,
                "created_at": created_at,
                "actor_login": actor_login,
                "actor_id": actor_id,
                "tag": tag,
                "issue_body_hash": live_hash,
                "run_id": args.run_id,
            }
            events.append(ev)
            new_events.append(ev)
            state = reduce_events(events, stewards, now_iso)
            add_label(args.repo, inum, "ready", token)
            post_comment(
                args.repo,
                inum,
                f"[ledger] Recorded `/ready` (comment_id=`{cid}`, `issue_body_hash={live_hash[:16]}...`).",
                token,
            )

        elif cmd == "claim":
            if not ist or ist.get("status") == "open":
                ev = {
                    "type": "claim_refused",
                    "reason": "NOT_READY",
                    "issue_number": inum,
                    "github_issue_id": github_issue_id,
                    "comment_id": cid,
                    "created_at": created_at,
                    "actor_login": actor_login,
                    "actor_id": actor_id,
                    "tag": tag,
                    "issue_body_hash": live_hash,
                    "run_id": args.run_id,
                }
                events.append(ev)
                new_events.append(ev)
                state = reduce_events(events, stewards, now_iso)
                post_comment(
                    args.repo,
                    inum,
                    f"[ledger] Refused `/claim` ({tag or cid}, comment_id=`{cid}`): `NOT_READY`.",
                    token,
                )
            elif ist.get("ready_body_hash") != live_hash:
                ev = {
                    "type": "claim_refused",
                    "reason": "ISSUE_BODY_MUTATED",
                    "issue_number": inum,
                    "github_issue_id": github_issue_id,
                    "comment_id": cid,
                    "created_at": created_at,
                    "actor_login": actor_login,
                    "actor_id": actor_id,
                    "tag": tag,
                    "issue_body_hash": live_hash,
                    "expected_body_hash": ist.get("ready_body_hash"),
                    "run_id": args.run_id,
                }
                events.append(ev)
                new_events.append(ev)
                state = reduce_events(events, stewards, now_iso)
                post_comment(
                    args.repo,
                    inum,
                    f"[ledger] Refused `/claim` ({tag or cid}, comment_id=`{cid}`): `ISSUE_BODY_MUTATED` (expected `{str(ist.get('ready_body_hash'))[:16]}...`, got `{live_hash[:16]}...`).",
                    token,
                )
            elif ist.get("active_claim") is not None:
                winner = ist["active_claim"]
                ev = {
                    "type": "claim_refused",
                    "reason": "ALREADY_CLAIMED",
                    "winner_comment_id": winner["comment_id"],
                    "issue_number": inum,
                    "github_issue_id": github_issue_id,
                    "comment_id": cid,
                    "created_at": created_at,
                    "actor_login": actor_login,
                    "actor_id": actor_id,
                    "tag": tag,
                    "issue_body_hash": live_hash,
                    "run_id": args.run_id,
                }
                events.append(ev)
                new_events.append(ev)
                state = reduce_events(events, stewards, now_iso)
                post_comment(
                    args.repo,
                    inum,
                    f"[ledger] Refused `/claim` ({tag or cid}, comment_id=`{cid}`): `ALREADY_CLAIMED` (winner comment_id=`{winner['comment_id']}`, tag=`{winner.get('tag','')}`).",
                    token,
                )
            else:
                ev = {
                    "type": "claim_accepted",
                    "issue_number": inum,
                    "github_issue_id": github_issue_id,
                    "comment_id": cid,
                    "created_at": created_at,
                    "actor_login": actor_login,
                    "actor_id": actor_id,
                    "tag": tag,
                    "issue_body_hash": live_hash,
                    "run_id": args.run_id,
                }
                events.append(ev)
                new_events.append(ev)
                state = reduce_events(events, stewards, now_iso)
                add_label(args.repo, inum, "claimed", token)
                post_comment(
                    args.repo,
                    inum,
                    f"[ledger] Accepted `/claim` ({tag or cid}, comment_id=`{cid}`) — deterministic winner (`issue_body_hash={live_hash[:16]}...`).",
                    token,
                )

        elif cmd == "unclaim":
            if ist and ist.get("active_claim"):
                ev = {
                    "type": "claim_released",
                    "issue_number": inum,
                    "github_issue_id": github_issue_id,
                    "comment_id": cid,
                    "created_at": created_at,
                    "actor_login": actor_login,
                    "actor_id": actor_id,
                    "tag": tag,
                    "run_id": args.run_id,
                }
                events.append(ev)
                new_events.append(ev)
                state = reduce_events(events, stewards, now_iso)
                post_comment(args.repo, inum, f"[ledger] Released claim on #{inum} (comment_id=`{cid}`).", token)

    # Always write full deterministic projection
    if new_events:
        with ndjson_path.open("a", encoding="utf-8") as f:
            for ev in new_events:
                f.write(json.dumps(ev, sort_keys=True) + "\n")

    final_state = reduce_events(events, stewards, now_iso)
    json_path.write_text(json.dumps(final_state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"[reconcile] appended={len(new_events)} total_events={len(events)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
