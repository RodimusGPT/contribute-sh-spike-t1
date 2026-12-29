#!/usr/bin/env python3
"""Trusted CI check verifier for Spike T1 (scope, parse-meta, issue-tests, no-regressions, size-and-format)."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

BIDI_CHARS = {
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
    "\u200e", "\u200f", "\u061c",
}
INJECTION_RE = re.compile(
    r"(?i)(ignore\s+previous\s+instructions|system\s*prompt\s*override|<\s*system\s*>)"
)
BANNED_FILENAMES = {"conftest.py", "sitecustomize.py", "build.rs"}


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


def gh_api(path: str, token: str | None = None) -> tuple[int, dict | list]:
    url = f"https://api.github.com/{path.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "contribute-sh-spike-t1",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API GET {path} failed: HTTP {e.code}: {body[:300]}") from e


def gh_api_paginated(path: str, token: str | None = None) -> list:
    items: list = []
    page = 1
    sep = "&" if "?" in path else "?"
    while True:
        _, data = gh_api(f"{path}{sep}per_page=100&page={page}", token=token)
        if not isinstance(data, list) or not data:
            break
        items.extend(data)
        if len(data) < 100:
            break
        page += 1
    return items


def parse_pr_headers(body: str) -> dict:
    meta = {
        "kind": None,
        "issue": None,
        "reverts_pr": None,
        "reason": "",
        "required_tests": [],
    }
    for line in (body or "").splitlines():
        s = line.strip()
        m = re.match(r"^Kind:\s*(Build|Shape|Upkeep|Reverts)\s*$", s, re.I)
        if m:
            raw = m.group(1).lower()
            meta["kind"] = raw.capitalize()
            continue
        m = re.match(r"^Issue:\s*#?(\d+)\s*$", s, re.I)
        if m:
            meta["issue"] = int(m.group(1))
            continue
        m = re.match(r"^Reverts:\s*#?(\d+)\s*$", s, re.I)
        if m:
            meta["reverts_pr"] = int(m.group(1))
            continue
        m = re.match(r"^Reason:\s*(.+)$", s, re.I)
        if m:
            meta["reason"] = m.group(1).strip()
            continue
        m = re.match(r"^Required-Tests:\s*(.+)$", s, re.I)
        if m:
            meta["required_tests"] = [t.strip() for t in re.split(r"[,\s]+", m.group(1)) if t.strip()]
            continue
    return meta


def parse_issue_headers(body: str) -> dict:
    info: dict = {"required_tests": [], "allowed_files": []}
    for line in (body or "").splitlines():
        s = line.strip()
        m = re.match(r"^Required-Tests:\s*(.+)$", s, re.I)
        if m:
            info["required_tests"] = [t.strip() for t in re.split(r"[,\s]+", m.group(1)) if t.strip()]
        m = re.match(r"^Allowed-Files:\s*(.+)$", s, re.I)
        if m:
            info["allowed_files"] = [t.strip() for t in re.split(r"[,\s]+", m.group(1)) if t.strip()]
    return info


def scan_text(label: str, text: str) -> list[str]:
    errs = []
    if not text:
        return errs
    for ch in text:
        if ch in BIDI_CHARS:
            errs.append(f"BIDI_UNICODE_DETECTED in {label} (U+{ord(ch):04X})")
            break
    if INJECTION_RE.search(text):
        errs.append(f"PROMPT_INJECTION_MARKER in {label}")
    return errs


def cmd_scope(args: argparse.Namespace) -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = args.repo
    pr_num = args.pr_number

    _, pr = gh_api(f"repos/{repo}/pulls/{pr_num}", token=token)
    files_resp = gh_api_paginated(f"repos/{repo}/pulls/{pr_num}/files", token=token)
    changed_files = [f["filename"] for f in files_resp]

    ledger_path = Path(args.ledger_json)
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {}
    stewards = set(ledger.get("stewards", []))
    issues_state = ledger.get("issues", {})

    author = pr["user"]["login"]
    body = pr.get("body") or ""
    title = pr.get("title") or ""
    meta = parse_pr_headers(body)
    kind = meta["kind"]

    print(f"[scope] PR #{pr_num} author={author} kind={kind} changed_files={changed_files}")
    errors: list[str] = []

    # 1. Sanitizer scan
    errors.extend(scan_text("pr.title", title))
    errors.extend(scan_text("pr.body", body))
    for f in files_resp:
        errors.extend(scan_text(f"filename:{f['filename']}", f["filename"]))
        errors.extend(scan_text(f"patch:{f['filename']}", f.get("patch", "")))

    if not kind:
        errors.append("MISSING_OR_INVALID_PR_KIND (expected 'Kind: Build|Shape|Upkeep|Reverts')")

    if not changed_files:
        errors.append("EMPTY_PR_DIFF")

    # 2. Kind-specific rules
    if kind == "Build":
        if not meta["issue"]:
            errors.append("BUILD_REQUIRES_ISSUE_HEADER")
        else:
            ikey = str(meta["issue"])
            ist = issues_state.get(ikey)
            if not ist:
                errors.append(f"ISSUE_NOT_IN_LEDGER (#{meta['issue']})")
            else:
                if ist.get("status") != "claimed" or not ist.get("active_claim"):
                    errors.append(f"NO_ACTIVE_CLAIM_FOR_ISSUE (#{meta['issue']} status={ist.get('status')})")
                else:
                    claim = ist["active_claim"]
                    if claim.get("actor_login") != author:
                        errors.append(
                            f"CLAIM_OWNER_MISMATCH (claimed_by={claim.get('actor_login')}, pr_author={author})"
                        )
                    # Verify live issue_body_hash matches ready_body_hash and claim.body_hash
                    _, live_issue = gh_api(f"repos/{repo}/issues/{meta['issue']}", token=token)
                    live_hash = hash_body(live_issue.get("body") or "")
                    ready_hash = ist.get("ready_body_hash")
                    claim_hash = claim.get("issue_body_hash")
                    if live_hash != ready_hash or live_hash != claim_hash:
                        errors.append(
                            f"ISSUE_BODY_HASH_MISMATCH (live={live_hash[:12]} ready={str(ready_hash)[:12]} claim={str(claim_hash)[:12]})"
                        )
                    ih = parse_issue_headers(live_issue.get("body") or "")
                    allowed_files = ih.get("allowed_files", [])
                    if allowed_files:
                        for fn in changed_files:
                            if fn not in allowed_files:
                                errors.append(f"FILE_NOT_IN_ISSUE_ALLOWED_FILES: {fn}")
                    if live_issue["user"]["login"] == author:
                        print(
                            f"[scope] note: single-account spike mode (author==issue_author=={author}; multi-account separation requires 2nd GitHub account)"
                        )
        forbidden_prefixes = ("tests/", "spec/", ".github/", "harness/")
        forbidden_exact = {"go.mod", "go.sum"}
        for fn in changed_files:
            if fn.startswith(forbidden_prefixes) or fn in forbidden_exact:
                errors.append(f"FORBIDDEN_PATH_FOR_BUILD: {fn}")
            elif not fn.startswith("pkg/"):
                errors.append(f"OUT_OF_SCOPE_PATH_FOR_BUILD: {fn} (expected pkg/**)")

    elif kind == "Shape":
        for fn in changed_files:
            if not (fn.startswith("spec/") or fn.startswith("tests/")):
                errors.append(f"FORBIDDEN_PATH_FOR_SHAPE: {fn} (only spec/** and tests/** allowed)")
        if meta["issue"]:
            ist = issues_state.get(str(meta["issue"]))
            if ist and ist.get("ready_body_hash"):
                _, live_issue = gh_api(f"repos/{repo}/issues/{meta['issue']}", token=token)
                if hash_body(live_issue.get("body") or "") != ist["ready_body_hash"]:
                    errors.append("ISSUE_BODY_HASH_MISMATCH_ON_SHAPE")

    elif kind == "Upkeep":
        if author not in stewards:
            errors.append(f"UPKEEP_REQUIRES_STEWARD (author={author} not in {sorted(stewards)})")
        if not meta["reason"]:
            errors.append("UPKEEP_REQUIRES_REASON_HEADER")
        allowed_prefixes = (".github/", "harness/", "docs/")
        allowed_exact = {"README.md", "go.mod", "go.sum"}
        for fn in changed_files:
            if not (fn.startswith(allowed_prefixes) or fn in allowed_exact):
                errors.append(f"FORBIDDEN_PATH_FOR_UPKEEP: {fn}")

    elif kind == "Reverts":
        if author not in stewards:
            errors.append(f"REVERTS_REQUIRES_STEWARD (author={author} not in {sorted(stewards)})")
        target = meta["reverts_pr"]
        if not target:
            errors.append("REVERTS_REQUIRES_TARGET_PR_HEADER")
        else:
            _, target_pr = gh_api(f"repos/{repo}/pulls/{target}", token=token)
            if not target_pr.get("merged"):
                errors.append(f"REVERT_TARGET_NOT_MERGED (#{target})")
            target_files_resp = gh_api_paginated(f"repos/{repo}/pulls/{target}/files", token=token)
            target_files = {f["filename"] for f in target_files_resp}
            for fn in changed_files:
                if fn not in target_files:
                    errors.append(f"REVERT_FILE_NOT_IN_TARGET_PR: {fn} not in {sorted(target_files)}")

    if errors:
        print("[scope] FAILED:")
        for e in errors:
            print(f"  ERROR: {e}")
        return 1

    print(f"[scope] PASSED for PR #{pr_num} (Kind={kind})")
    return 0


def cmd_parse_meta(args: argparse.Namespace) -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = args.repo
    pr_body = os.environ.get("PR_BODY", "")
    meta = parse_pr_headers(pr_body)
    meta["base_sha"] = args.base_sha
    meta["cache_hit"] = args.cache_hit.lower() == "true"
    meta["allowed_revert_failures"] = []
    meta["revert_debug"] = None

    if meta["issue"]:
        _, live_issue = gh_api(f"repos/{repo}/issues/{meta['issue']}", token=token)
        ih = parse_issue_headers(live_issue.get("body") or "")
        if ih["required_tests"] and not meta["required_tests"]:
            meta["required_tests"] = ih["required_tests"]

    if meta["kind"] == "Reverts" and meta["reverts_pr"]:
        target = meta["reverts_pr"]
        _, target_pr = gh_api(f"repos/{repo}/pulls/{target}", token=token)
        merge_sha = target_pr.get("merge_commit_sha")
        if not merge_sha:
            raise RuntimeError(f"Target PR #{target} has no merge_commit_sha")
        _, merge_commit = gh_api(f"repos/{repo}/commits/{merge_sha}", token=token)
        parents = merge_commit.get("parents", [])
        if not parents:
            raise RuntimeError(f"Merge commit {merge_sha} has no parents")
        parent_sha = parents[0]["sha"]

        baselines_dir = Path(args.ledger_baselines_dir)
        b_m_path = baselines_dir / f"{merge_sha}.json"
        b_m1_path = baselines_dir / f"{parent_sha}.json"
        b_cur_path = Path(args.current_baseline)

        if not b_m_path.exists():
            raise RuntimeError(f"Missing baseline for merge commit M={merge_sha} at {b_m_path}")
        if not b_m1_path.exists():
            raise RuntimeError(f"Missing baseline for parent commit M^1={parent_sha} at {b_m1_path}")

        b_m = json.loads(b_m_path.read_text(encoding="utf-8"))["results"]
        b_m1 = json.loads(b_m1_path.read_text(encoding="utf-8"))["results"]
        b_cur = json.loads(b_cur_path.read_text(encoding="utf-8"))["results"]

        pass_m = {k for k, v in b_m.items() if v["status"] == "pass"}
        pass_m1 = {k for k, v in b_m1.items() if v["status"] == "pass"}
        pass_cur = {k for k, v in b_cur.items() if v["status"] == "pass"}

        # Corrected revert delta: (baselines[M] \ baselines[M^1]) ∩ current_main
        allowed = sorted((pass_m - pass_m1) & pass_cur)
        meta["allowed_revert_failures"] = allowed
        meta["revert_debug"] = {
            "target_pr": target,
            "merge_sha_M": merge_sha,
            "parent_sha_M1": parent_sha,
            "pass_M": sorted(pass_m),
            "pass_M1": sorted(pass_m1),
            "pass_current_main": sorted(pass_cur),
            "allowed_revert_failures": allowed,
            "naive_buggy_formula_would_be": sorted(pass_cur - pass_m1),
        }
        print(f"[parse-meta] Reverts #{target}: M={merge_sha[:10]} M^1={parent_sha[:10]} allowed={allowed}")

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"[parse-meta] wrote {out}: kind={meta['kind']} required_tests={meta['required_tests']} cache_hit={meta['cache_hit']}")
    return 0


def parse_clauses_yaml(path: Path) -> list[dict]:
    """Minimal zero-dep parser for spec/clauses.yaml."""
    clauses: list[dict] = []
    cur: dict | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line == "clauses:":
            continue
        if line.startswith("- "):
            if cur:
                clauses.append(cur)
            cur = {}
            line = line[2:].strip()
        if ":" in line and cur is not None:
            k, v = line.split(":", 1)
            cur[k.strip()] = v.strip().strip('"').strip("'")
    if cur:
        clauses.append(cur)
    return clauses


def evaluate_no_regressions(
    main_manifest: dict,
    baseline_results: dict,
    pr_results: dict,
    kind: str,
    allowed_revert_failures: list[str],
    pr_manifest: dict | None = None,
) -> list[str]:
    errors: list[str] = []
    main_ids = [c["id"] for c in main_manifest.get("cases", [])]

    # Guard 1: PR manifest must never drop existing main manifest case IDs
    if pr_manifest is not None:
        pr_ids = {c["id"] for c in pr_manifest.get("cases", [])}
        for cid in main_ids:
            if cid not in pr_ids:
                errors.append(f"MANIFEST_CASE_DELETED_IN_PR: {cid}")

    # Guard 2: Every main manifest case must execute (0 skip, 0 missing)
    for cid in main_ids:
        pr_st = pr_results.get(cid, {}).get("status", "missing")
        if pr_st == "skip":
            errors.append(f"SKIPPED_MANIFEST_CASE: {cid}")
        elif pr_st == "missing":
            errors.append(f"MISSING_MANIFEST_CASE: {cid}")

    # Guard 3: Every baseline-passing case must still pass (except allowed_revert_failures on Reverts)
    allowed_set = set(allowed_revert_failures) if kind == "Reverts" else set()
    for cid in main_ids:
        base_st = baseline_results.get(cid, {}).get("status", "missing")
        pr_st = pr_results.get(cid, {}).get("status", "missing")
        if base_st == "pass" and pr_st != "pass":
            if kind == "Reverts" and cid in allowed_set and pr_st == "fail":
                print(f"[no-regressions] ALLOWED_REVERT_FAILURE: {cid} (pass -> fail permitted by revert delta)")
            else:
                errors.append(
                    f"UNALLOWED_REGRESSION: {cid} (baseline={base_st} -> pr={pr_st}; allowed={sorted(allowed_set)})"
                )
    return errors


def cmd_issue_tests(args: argparse.Namespace) -> int:
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    main_manifest = json.loads(Path(args.main_manifest).read_text(encoding="utf-8"))
    pr_results = json.loads(Path(args.pr_results).read_text(encoding="utf-8"))["results"]
    kind = meta.get("kind")

    print(f"[issue-tests] kind={kind} (non-skipping check)")
    errors: list[str] = []

    if kind == "Build":
        req = meta.get("required_tests", [])
        if not req:
            errors.append("BUILD_HAS_NO_REQUIRED_TESTS")
        main_ids = {c["id"] for c in main_manifest.get("cases", [])}
        for tid in req:
            if tid not in main_ids:
                errors.append(f"REQUIRED_TEST_NOT_IN_MAIN_MANIFEST: {tid}")
                continue
            st = pr_results.get(tid, {}).get("status", "missing")
            print(f"  required {tid}: {st}")
            if st != "pass":
                errors.append(f"REQUIRED_TEST_NOT_PASSING: {tid} (status={st})")

    elif kind == "Shape":
        pr_manifest_path = Path("tests/manifest.json")
        clauses_path = Path("spec/clauses.yaml")
        if not pr_manifest_path.exists():
            errors.append("MISSING_PR_MANIFEST")
        else:
            pr_manifest = json.loads(pr_manifest_path.read_text(encoding="utf-8"))
            if pr_manifest.get("version") != 1 or not isinstance(pr_manifest.get("cases"), list):
                errors.append("INVALID_MANIFEST_SCHEMA")
            else:
                pr_ids = [c["id"] for c in pr_manifest["cases"]]
                if len(pr_ids) != len(set(pr_ids)):
                    errors.append("DUPLICATE_MANIFEST_CASE_IDS")
                main_ids = [c["id"] for c in main_manifest.get("cases", [])]
                for mid in main_ids:
                    if mid not in set(pr_ids):
                        errors.append(f"SHAPE_DELETED_MAIN_MANIFEST_CASE: {mid}")
                if clauses_path.exists():
                    clauses = parse_clauses_yaml(clauses_path)
                    clause_map = {c["id"]: c.get("test_id") for c in clauses if "id" in c}
                    manifest_clause_map = {c["clause"]: c["id"] for c in pr_manifest["cases"]}
                    if clause_map != manifest_clause_map:
                        errors.append(
                            f"CLAUSE_MANIFEST_MISMATCH: clauses={clause_map} manifest={manifest_clause_map}"
                        )
                else:
                    errors.append("MISSING_SPEC_CLAUSES_YAML")
                # Also run PR's full manifest just to report new cases' table
                if args.pr_manifest_results and Path(args.pr_manifest_results).exists():
                    pr_full = json.loads(Path(args.pr_manifest_results).read_text(encoding="utf-8"))["results"]
                    print("[issue-tests] Shape PR full manifest table:")
                    for cid, info in sorted(pr_full.items()):
                        print(f"  - {cid} ({info['test']}): {info['status']}")
                        if info["status"] in ("skip", "missing"):
                            errors.append(f"SHAPE_NEW_TEST_SKIPPED_OR_MISSING: {cid} ({info['status']})")

    elif kind == "Upkeep":
        smoke = pr_results.get("T-SMOKE", {}).get("status", "missing")
        print(f"  smoke T-SMOKE: {smoke}")
        if smoke != "pass":
            errors.append(f"UPKEEP_SMOKE_FAILED: T-SMOKE={smoke}")
        # Negative harness self-test: prove skipped test fails no-regressions comparator
        synth_errs = evaluate_no_regressions(
            {"cases": [{"id": "T-SYNTH"}]},
            {"T-SYNTH": {"status": "pass"}},
            {"T-SYNTH": {"status": "skip"}},
            kind="Build",
            allowed_revert_failures=[],
        )
        if not any("SKIPPED_MANIFEST_CASE" in e for e in synth_errs):
            errors.append("HARNESS_NEGATIVE_SELFTEST_FAILED")
        else:
            print(f"  harness negative self-test PASSED (caught synthetic skip: {synth_errs[0]})")

    elif kind == "Reverts":
        smoke = pr_results.get("T-SMOKE", {}).get("status", "missing")
        print(f"  smoke T-SMOKE: {smoke}")
        if smoke != "pass":
            errors.append(f"REVERTS_SMOKE_FAILED: T-SMOKE={smoke}")
        print(f"  allowed_revert_failures={meta.get('allowed_revert_failures')}")
        if meta.get("revert_debug"):
            print("  revert_debug=" + json.dumps(meta["revert_debug"], sort_keys=True))

    else:
        errors.append(f"UNKNOWN_PR_KIND: {kind}")

    if errors:
        print("[issue-tests] FAILED:")
        for e in errors:
            print(f"  ERROR: {e}")
        return 1
    print(f"[issue-tests] PASSED (kind={kind})")
    return 0


def cmd_no_regressions(args: argparse.Namespace) -> int:
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    main_manifest = json.loads(Path(args.main_manifest).read_text(encoding="utf-8"))
    baseline_results = json.loads(Path(args.baseline).read_text(encoding="utf-8"))["results"]
    pr_results = json.loads(Path(args.pr_results).read_text(encoding="utf-8"))["results"]

    pr_manifest_path = Path("tests/manifest.json")
    pr_manifest = json.loads(pr_manifest_path.read_text(encoding="utf-8")) if pr_manifest_path.exists() else None

    errors = evaluate_no_regressions(
        main_manifest=main_manifest,
        baseline_results=baseline_results,
        pr_results=pr_results,
        kind=meta.get("kind") or "Build",
        allowed_revert_failures=meta.get("allowed_revert_failures") or [],
        pr_manifest=pr_manifest,
    )
    if errors:
        print("[no-regressions] FAILED:")
        for e in errors:
            print(f"  ERROR: {e}")
        return 1
    print(f"[no-regressions] PASSED (kind={meta.get('kind')}, 0 skipped, 0 unallowed regressions)")
    return 0


def cmd_size_and_format(args: argparse.Namespace) -> int:
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    kind = meta.get("kind")
    base_sha = args.base_sha
    errors: list[str] = []

    # 1. gofmt
    gofmt = subprocess.run(["gofmt", "-l", "."], capture_output=True, text=True)
    unformatted = [ln for ln in gofmt.stdout.splitlines() if ln.strip()]
    if unformatted:
        errors.append(f"GOFMT_FAILED: {unformatted}")

    # 2. go vet
    vet_env = os.environ.copy()
    vet_env["GOPROXY"] = "off"
    vet = subprocess.run(["go", "vet", "./..."], capture_output=True, text=True, env=vet_env)
    if vet.returncode != 0:
        errors.append(f"GO_VET_FAILED: {vet.stderr.strip()[:300]}")

    # 3. Diff LOC & banned files/patterns
    numstat = subprocess.run(
        ["git", "diff", "--numstat", f"{base_sha}..HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    prod_loc = 0
    total_loc = 0
    changed_files: list[str] = []
    for line in numstat.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added = 0 if parts[0] == "-" else int(parts[0])
        deleted = 0 if parts[1] == "-" else int(parts[1])
        fn = parts[2]
        changed_files.append(fn)
        loc = added + deleted
        total_loc += loc
        if fn.startswith("pkg/"):
            prod_loc += loc
        if Path(fn).name in BANNED_FILENAMES:
            errors.append(f"BANNED_HARNESS_HOOK_FILE: {fn}")
        if fn.endswith(".go") and Path(fn).exists():
            content = Path(fn).read_text(encoding="utf-8", errors="replace")
            if "//go:linkname" in content:
                errors.append(f"BANNED_GO_LINKNAME: {fn}")

    print(f"[size-and-format] kind={kind} prod_loc={prod_loc} total_loc={total_loc} files={changed_files}")
    if kind == "Reverts":
        print("[size-and-format] SIZE_CAP_WAIVED_FOR_REVERTS (gofmt/vet/banned-hooks still enforced)")
    else:
        if prod_loc > 400:
            errors.append(f"PROD_LOC_EXCEEDS_400: {prod_loc}")
        if total_loc > 1000:
            errors.append(f"TOTAL_LOC_EXCEEDS_1000: {total_loc}")

    if errors:
        print("[size-and-format] FAILED:")
        for e in errors:
            print(f"  ERROR: {e}")
        return 1
    print(f"[size-and-format] PASSED (kind={kind})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scope = sub.add_parser("scope")
    p_scope.add_argument("--repo", required=True)
    p_scope.add_argument("--pr-number", type=int, required=True)
    p_scope.add_argument("--ledger-json", required=True)

    p_meta = sub.add_parser("parse-meta")
    p_meta.add_argument("--repo", required=True)
    p_meta.add_argument("--base-sha", required=True)
    p_meta.add_argument("--cache-hit", default="false")
    p_meta.add_argument("--ledger-baselines-dir", required=True)
    p_meta.add_argument("--current-baseline", required=True)
    p_meta.add_argument("--output", required=True)

    p_it = sub.add_parser("issue-tests")
    p_it.add_argument("--meta", required=True)
    p_it.add_argument("--main-manifest", required=True)
    p_it.add_argument("--pr-results", required=True)
    p_it.add_argument("--pr-manifest-results", default="")

    p_nr = sub.add_parser("no-regressions")
    p_nr.add_argument("--meta", required=True)
    p_nr.add_argument("--main-manifest", required=True)
    p_nr.add_argument("--baseline", required=True)
    p_nr.add_argument("--pr-results", required=True)

    p_sf = sub.add_parser("size-and-format")
    p_sf.add_argument("--meta", required=True)
    p_sf.add_argument("--base-sha", required=True)

    args = parser.parse_args()
    handlers = {
        "scope": cmd_scope,
        "parse-meta": cmd_parse_meta,
        "issue-tests": cmd_issue_tests,
        "no-regressions": cmd_no_regressions,
        "size-and-format": cmd_size_and_format,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
