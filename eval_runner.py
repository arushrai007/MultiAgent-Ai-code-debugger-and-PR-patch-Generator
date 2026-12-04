import csv
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from openai.resources.chat import completions as openai_completions

import src.llm as llm_mod
import src.agents.analyzer as analyzer_mod
import src.agents.fixer as fixer_mod
from src.graph import build_graph

# ---------------------------------------------------------
# 1. TOKEN COUNTER HOOK (captures usage without editing src/llm.py)
# ---------------------------------------------------------
TOKEN_COUNTER = {"total_tokens": 0}
_orig_create = openai_completions.Completions.create

def _tracked_create(self, *args, **kwargs):
    resp = _orig_create(self, *args, **kwargs)
    if getattr(resp, "usage", None) and getattr(resp.usage, "total_tokens", None):
        TOKEN_COUNTER["total_tokens"] += resp.usage.total_tokens
    return resp

openai_completions.Completions.create = _tracked_create


# ---------------------------------------------------------
# 2. DEFINE YOUR BENCHMARK TASKS HERE
# Each item: {"id": str, "benchmark": "QuixBugs"|"BugsInPy"|"Demo",
#             "file_path": str, "source_code": str,
#             "error_log": str, "oracle_test_code": str}
# ---------------------------------------------------------
def load_demo_tasks():
    tasks = []
    # Example using your repo's built-in demo_bugs (replace/extend with QuixBugs & BugsInPy)
    b1_src = open("demo_bugs/bug1_off_by_one/calculator.py", encoding="utf-8").read()
    b1_test = open("demo_bugs/bug1_off_by_one/test_calculator.py", encoding="utf-8").read()
    tasks.append({
        "id": "demo_bug1_calculator",
        "benchmark": "Demo",
        "file_path": "calculator.py",
        "source_code": b1_src,
        "error_log": "AssertionError in test_calculator.py: off-by-one boundary error",
        "oracle_test_code": b1_test,
    })

    b2_src = open("demo_bugs/bug2_ecommerce_platform/ecommerce_platform.py", encoding="utf-8").read()
    b2_test = open("demo_bugs/bug2_ecommerce_platform/test_ecommerce.py", encoding="utf-8").read()
    tasks.append({
        "id": "demo_bug2_ecommerce",
        "benchmark": "Demo",
        "file_path": "ecommerce_platform.py",
        "source_code": b2_src,
        "error_log": "AssertionError in test_ecommerce.py: gold tier discount mismatch",
        "oracle_test_code": b2_test,
    })
    return tasks


# ---------------------------------------------------------
# 3. ORACLE EVALUATOR (runs hidden human-written tests)
# ---------------------------------------------------------
def run_oracle_tests(fixed_code: str, file_path: str, oracle_test_code: str) -> bool:
    if not fixed_code or not fixed_code.strip():
        return False
    with tempfile.TemporaryDirectory() as tmp:
        base_name = os.path.basename(file_path)
        with open(os.path.join(tmp, base_name), "w", encoding="utf-8") as f:
            f.write(fixed_code)
        with open(os.path.join(tmp, "test_oracle.py"), "w", encoding="utf-8") as f:
            f.write(oracle_test_code)
        env = os.environ.copy()
        env["PYTHONPATH"] = tmp
        res = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "test_oracle.py"],
            cwd=tmp, capture_output=True, text=True, env=env, timeout=20
        )
        return res.returncode == 0


# ---------------------------------------------------------
# 4. CONFIGURATION RUNNERS (C0 to C4)
# ---------------------------------------------------------
def run_c0_single_prompt(task: dict) -> dict:
    sys_prompt = "You are an expert Python debugger. Fix the bug and return JSON: {\"fixed_code\": \"...\"}"
    user_prompt = f"File: {task['file_path']}\nError:\n{task['error_log']}\n\nCode:\n```python\n{task['source_code']}\n```"
    try:
        data = llm_mod.call_llm_json(sys_prompt, user_prompt)
        fixed = data.get("fixed_code", "")
    except Exception:
        fixed = ""
    return {"fixed_code": fixed, "test_passed": False, "attempts": 1, "pr_url": ""}


def run_graph_config(task: dict, config_id: str) -> dict:
    # Ensure GITHUB_TOKEN is unset during benchmark ablations unless testing RQ6 PR creation
    orig_token = os.environ.pop("GITHUB_TOKEN", None)

    max_attempts = 1 if config_id == "C4" else 3
    init_state = {
        "source_code": task["source_code"],
        "file_path": task["file_path"],
        "error_log": task["error_log"],
        "attempts": 0,
        "max_attempts": max_attempts,
        "logs": [],
    }

    # Ablation hooks for C2 (No structure) and C3 (No test context)
    orig_fixer_run = fixer_mod.run
    if config_id == "C3":
        def fixer_no_tests(state):
            masked = dict(state)
            masked["generated_tests"] = ""
            return orig_fixer_run(masked)
        fixer_mod.run = fixer_no_tests

    try:
        graph = build_graph()
        final_state = graph.invoke(init_state)
    finally:
        fixer_mod.run = orig_fixer_run
        if orig_token is not None:
            os.environ["GITHUB_TOKEN"] = orig_token

    return final_state


# ---------------------------------------------------------
# 5. WILSON INTERVAL & SUMMARY AGGREGATION
# ---------------------------------------------------------
def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + (z**2) / n
    center = (p + (z**2) / (2 * n)) / denom
    margin = (z * math.sqrt((p * (1 - p)) / n + (z**2) / (4 * n**2))) / denom
    return (max(0.0, center - margin), min(1.0, center + margin))


def main():
    tasks = load_demo_tasks()  # Replace/append QuixBugs + BugsInPy loader here
    configs = ["C0", "C1", "C2", "C3", "C4"]
    repeats = 3
    rows = []

    for cfg in configs:
        for task in tasks:
            for r in range(1, repeats + 1):
                TOKEN_COUNTER["total_tokens"] = 0
                t0 = time.perf_counter()

                if cfg == "C0":
                    out = run_c0_single_prompt(task)
                else:
                    out = run_graph_config(task, cfg)

                elapsed = round(time.perf_counter() - t0, 2)
                plausible = bool(out.get("test_passed", False))
                fixed = run_oracle_tests(out.get("fixed_code", ""), task["file_path"], task["oracle_test_code"])
                pr_opened = str(out.get("pr_url", "")).startswith("https://github.com/")

                row = {
                    "config": cfg,
                    "task_id": task["id"],
                    "run": r,
                    "plausible": int(plausible),
                    "fixed": int(fixed),
                    "overfit": int(plausible and not fixed),
                    "attempts": out.get("attempts", 1),
                    "tokens": TOKEN_COUNTER["total_tokens"],
                    "wall_time_s": elapsed,
                    "pr_opened": int(pr_opened),
                }
                rows.append(row)
                print(row)

    with open("benchmark_results.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    print("\n=== TABLE 5 & TABLE 6 SUMMARY ===")
    by_cfg = defaultdict(list)
    for row in rows:
        by_cfg[row["config"]].append(row)

    for cfg in configs:
        grp = by_cfg[cfg]
        n = len(grp)
        n_fixed = sum(x["fixed"] for x in grp)
        n_plausible = sum(x["plausible"] for x in grp)
        n_overfit = sum(x["overfit"] for x in grp)
        lo, hi = wilson_ci(n_fixed, n)
        overfit_rate = (n_overfit / n_plausible * 100) if n_plausible else 0.0
        mean_att = sum(x["attempts"] for x in grp) / n
        mean_tok = sum(x["tokens"] for x in grp) / n
        mean_sec = sum(x["wall_time_s"] for x in grp) / n
        print(
            f"{cfg}: Runs={n} | Fix={n_fixed}/{n} ({n_fixed/n*100:.1f}%) "
            f"| 95% CI=[{lo*100:.1f}%, {hi*100:.1f}%] | Overfit={overfit_rate:.1f}% "
            f"| AvgAttempts={mean_att:.2f} | AvgTokens={mean_tok:.0f} | AvgTime={mean_sec:.2f}s"
        )


if __name__ == "__main__":
    main()
