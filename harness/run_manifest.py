#!/usr/bin/env python3
"""Run Go tests against a pinned manifest.json and emit deterministic JSON results."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def run_manifest(manifest_path: Path, output_path: Path, commit: str, source: str) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cases = manifest.get("cases", [])
    pkgs = sorted({c["pkg"] for c in cases})

    env = os.environ.copy()
    env["GOPROXY"] = "off"

    test_status: dict[str, str] = {}
    build_failed = False
    raw_errors: list[str] = []

    if pkgs:
        cmd = ["go", "test", "-json", "-count=1", *pkgs]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                raw_errors.append(line)
                continue
            action = ev.get("Action")
            test_name = ev.get("Test")
            if action == "build-fail":
                build_failed = True
            if test_name and action in ("pass", "fail", "skip"):
                prev = test_status.get(test_name)
                # Explicit precedence: skip > fail > pass (never let pass mask a skip/fail)
                if action == "skip" or prev == "skip":
                    test_status[test_name] = "skip"
                elif action == "fail" or prev == "fail":
                    test_status[test_name] = "fail"
                else:
                    test_status[test_name] = "pass"
        if proc.stderr.strip():
            raw_errors.append(proc.stderr.strip())

    results = {}
    for c in cases:
        cid = c["id"]
        tname = c["test"]
        status = test_status.get(tname, "missing")
        results[cid] = {
            "test": tname,
            "clause": c.get("clause", ""),
            "pkg": c.get("pkg", ""),
            "manifest_status": c.get("status", "active"),
            "status": status,
        }

    payload = {
        "commit": commit,
        "manifest_source": source,
        "build_failed": build_failed,
        "results": results,
        "errors": raw_errors[:10],
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(f"[run_manifest] commit={commit} source={source} build_failed={build_failed}")
    for cid, info in sorted(results.items()):
        print(f"  - {cid} ({info['test']}): {info['status']}")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--source", default="unknown")
    args = parser.parse_args()
    run_manifest(Path(args.manifest), Path(args.output), args.commit, args.source)
    return 0


if __name__ == "__main__":
    sys.exit(main())
