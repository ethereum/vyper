#!/usr/bin/env python3
"""Measure gas usage of snekmate's foundry test suite at each optimization level.

Usage:
    python .github/scripts/measure_gas.py --snekmate-dir /path/to/snekmate
    python .github/scripts/measure_gas.py --snekmate-dir /path/to/snekmate --include-fuzz
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# legacy: O2, Os only
# venom: O2, O3, Os
LEGACY_OPT_LEVELS = ["O2", "Os"]
VENOM_OPT_LEVELS = ["O2", "O3", "Os"]


def is_fuzz(kind):
    # classify from forge's own result kind rather than test-name heuristics:
    # snekmate names its randomized tests testFuzz.../statefulFuzz..., which a
    # testFuzz_/invariant_ prefix check misses. fuzz gas is corpus-sensitive
    # across compiler builds (the fuzz dictionary is harvested from bytecode),
    # so misclassifying them as deterministic produces phantom gas diffs
    return isinstance(kind, dict) and ("Fuzz" in kind or "Invariant" in kind)


def extract_gas(kind):
    # forge --json reports kind as {"Unit": {"gas": N}} | {"Fuzz": {"median_gas": N, ...}} |
    # {"Invariant": {...}}; pick the one numeric field that represents this run's gas
    if not isinstance(kind, dict):
        return None
    for v in kind.values():
        if not isinstance(v, dict):
            continue
        if "gas" in v:
            return v["gas"]
        # fuzz/invariant have no scalar gas; median is the most stable representative
        if "median_gas" in v:
            return v["median_gas"]
    return None


def run_forge(snekmate_dir, opt_level, experimental, vyper_path, wrapper_dir, include_fuzz):
    # snekmate's tests compile through lib/utils/compile.py, which runs `vyper`
    # from PATH and takes only experimental_codegen from the foundry profile,
    # so the optimization level is injected by a wrapper placed first on PATH
    wrapper = Path(wrapper_dir) / "vyper"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(vyper_path)} -O {opt_level} "$@"\n')
    wrapper.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = wrapper_dir + os.pathsep + env["PATH"]
    # forge's own build runs `vyper --standard-json`, which rejects -O
    env["FOUNDRY_VYPER_PATH"] = vyper_path
    # default-venom is snekmate's profile that enables experimental_codegen=True (Venom backend)
    env["FOUNDRY_PROFILE"] = "default-venom" if experimental else "default"
    # pin fuzz/invariant seeds: identical compiled code must produce identical
    # gas across runs, otherwise the diff drowns in fuzzer-input noise
    env["FOUNDRY_FUZZ_SEED"] = "0x1"
    env["FOUNDRY_INVARIANT_SEED"] = "0x1"
    cmd = ["forge", "test", "--json"]
    if include_fuzz:
        # --force clears the fuzz/invariant failures forge persists in its cache;
        # later runs would replay them, shifting the fuzz gas they report
        cmd.append("--force")
    else:
        # fuzz/invariant results are dropped (see is_fuzz), so generate no cases
        # for them; forge still reports each of these tests with its kind
        env["FOUNDRY_FUZZ_RUNS"] = "0"
        env["FOUNDRY_INVARIANT_RUNS"] = "0"
    proc = subprocess.run(cmd, cwd=snekmate_dir, env=env, capture_output=True, text=True)
    return proc


def measure(snekmate_dir, opt_level, experimental, vyper_path, wrapper_dir, include_fuzz):
    """Run the test suite with given settings. Returns its tests and metadata."""
    proc = run_forge(snekmate_dir, opt_level, experimental, vyper_path, wrapper_dir, include_fuzz)

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        print("forge produced no parseable JSON on stdout", file=sys.stderr)
        print("--- stderr ---", file=sys.stderr)
        print(proc.stderr, file=sys.stderr)
        print("--- stdout (head) ---", file=sys.stderr)
        print(proc.stdout[:2000], file=sys.stderr)
        sys.exit(proc.returncode if proc.returncode != 0 else 1)

    tests = {}
    total = 0
    passing = 0
    failing = 0
    skipped_fuzz = 0
    failing_names = []

    for suite_path, suite in data.items():
        contract_name = suite_path.split(":", 1)[1] if ":" in suite_path else suite_path
        for test_name, result in suite.get("test_results", {}).items():
            total += 1
            if not include_fuzz and is_fuzz(result.get("kind")):
                skipped_fuzz += 1
                continue
            status = result.get("status", "Unknown")
            full_name = f"{contract_name}:{test_name}"
            if status != "Success":
                failing += 1
                failing_names.append(full_name)
                tests[full_name] = {"gas": None, "status": status}
                continue
            gas = extract_gas(result.get("kind"))
            tests[full_name] = {"gas": gas, "status": status}
            passing += 1

    output = {
        "tests": tests,
        "metadata": {
            "total_tests_seen": total,
            "passing": passing,
            "failing": failing,
            "skipped_fuzz": skipped_fuzz,
            "failing_tests": failing_names,
        },
    }

    if proc.returncode != 0:
        print(f"forge exited {proc.returncode}; reporting {failing} failing tests", file=sys.stderr)

    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snekmate-dir", required=True, help="Path to snekmate checkout")
    parser.add_argument(
        "--include-fuzz", action="store_true", help="Include fuzz/invariant tests (noisy)"
    )
    args = parser.parse_args()

    vyper_path = shutil.which("vyper")
    assert vyper_path is not None

    tests = {}
    metadata = {"legacy": {}, "venom": {}}
    with tempfile.TemporaryDirectory() as wrapper_dir:
        for pipeline, experimental, opt_levels in (
            ("legacy", False, LEGACY_OPT_LEVELS),
            ("venom", True, VENOM_OPT_LEVELS),
        ):
            for opt in opt_levels:
                print(
                    f"Running forge test in {args.snekmate_dir} ({pipeline} -{opt})...",
                    file=sys.stderr,
                )
                output = measure(
                    args.snekmate_dir, opt, experimental, vyper_path, wrapper_dir, args.include_fuzz
                )
                for name, entry in output["tests"].items():
                    tests.setdefault(name, {"legacy": {}, "venom": {}})[pipeline][opt] = entry
                metadata[pipeline][opt] = output["metadata"]

    print(json.dumps({"tests": tests, "metadata": metadata}, indent=2))


if __name__ == "__main__":
    main()
