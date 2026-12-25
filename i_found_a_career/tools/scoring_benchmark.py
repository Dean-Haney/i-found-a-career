"""Bounded benchmark: today's Qwen/Llama alternation (arm A) against groups of three separate Qwen requests followed by three separate Llama audits (arm B).

Same jobs, same corrected prompts, same validation and audit requirements in both arms; only the ORDER and the model residency differ.
Residency is scoped IN MEMORY: arm B sets `client.keep_alive_override`, which the client passes to the Career bridge in that one call's environment; the bridge
applies it to its in-memory copy of the config. No file is edited, so there is nothing to restore and no crash can leave a changed configuration behind.
Evidence is archived (moved, never deleted) per arm under 07_agent_logs/benchmark/<stamp>/.

Preconditions, all checked before any model call: approval file (scope pilot or all), no local search, no protected production work, quiet hours clear,
free RAM at or above --min-free-gb (default 4.0), Ollama has no model loaded. `--dry-run` checks them and prints the plan without a model call.

Per call it reports (from Ollama's own server log): total time, prompt tokens and time, generated tokens and time, and the NON-TOKEN time (total minus prompt
reading minus generating). Non-token time includes model loading, GPU discovery, scheduling and response handling; it is not labelled "disk loading".
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(ROOT))
OLLAMA_LOG = Path(os.environ.get("LOCALAPPDATA", "")) / "Ollama" / "server.log"


# ------------------------------------------------------------------------------------------------------------------------ evidence
def parse_ollama_log(lines: list[str]) -> list[dict]:
    """One dict per /api/generate call: total seconds, prompt tokens and ms, generated tokens and ms, GPU-discovery timeouts seen, and the non-token time."""
    calls, pending = [], {"timeouts": 0, "stale_gpu_reads": 0, "gpu_free_in_runner_mib": None, "n_ctx": None}
    for line in lines:
        if "GPU discovery watchdog timed out" in line:
            pending["timeouts"] += 1
        elif "unable to refresh free memory" in line:
            pending["stale_gpu_reads"] += 1
        elif m := re.search(r"CUDA0 \(.*?\) \|\s+\d+ =\s+(\d+) \+", line):
            pending["gpu_free_in_runner_mib"] = int(m.group(1))
        elif m := re.search(r"llama_context: n_ctx\s+= (\d+)", line):
            pending["n_ctx"] = int(m.group(1))
        elif m := re.search(r"prompt eval time =\s+([\d.]+) ms /\s+(\d+) tokens", line):
            pending["prompt_ms"], pending["prompt_tokens"] = float(m.group(1)), int(m.group(2))
        elif m := re.search(r"^\s*\S*\s*slot print_timing.*?\|\s+eval time =\s+([\d.]+) ms /\s+(\d+) tokens", line) or re.search(r"\|\s+eval time =\s+([\d.]+) ms /\s+(\d+) tokens", line):
            pending["gen_ms"], pending["gen_tokens"] = float(m.group(1)), int(m.group(2))
        elif m := re.search(r"\[GIN\].*?\|\s+200 \|\s+([\d.]+)(ms|s|m)?[^|]*\|.*POST\s+\"/api/generate\"", line):
            total = float(m.group(1)) * {"ms": 0.001, "s": 1, "m": 60}.get(m.group(2) or "s", 1)
            if total > 1:                                            # the 0-token unload requests are ignored
                pending["total_s"] = total
                pending["non_token_s"] = round(total - pending.get("prompt_ms", 0) / 1000 - pending.get("gen_ms", 0) / 1000, 2)
                calls.append(pending)
            pending = {"timeouts": 0, "stale_gpu_reads": 0, "gpu_free_in_runner_mib": None, "n_ctx": None}
    return calls


class Sampler(threading.Thread):
    """Once a second: free RAM, Ollama-related process memory, GPU memory used. Written to a CSV kept as evidence."""

    def __init__(self, path: Path, free_ram):
        super().__init__(daemon=True)
        self.path, self.free_ram, self.stop_flag, self.rows = Path(path), free_ram, threading.Event(), []

    def run(self):
        while not self.stop_flag.is_set():
            gpu = ""
            try:
                gpu = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10).stdout.strip()
            except Exception:
                pass
            ollama = 0.0
            try:
                out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=10).stdout
                for row in csv.reader(out.splitlines()):
                    if row and row[0].lower() in ("ollama.exe", "llama-server.exe", "ollama app.exe"):
                        ollama += float(re.sub(r"[^\d]", "", row[4]) or 0) / 1024 / 1024
            except Exception:
                pass
            self.rows.append({"t": round(time.time(), 1), "free_ram_gb": round(self.free_ram(), 2), "ollama_gb": round(ollama, 2), "gpu_used_total_mib": gpu})
            self.stop_flag.wait(1.0)

    def finish(self):
        self.stop_flag.set()
        self.join(5)
        with open(self.path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=["t", "free_ram_gb", "ollama_gb", "gpu_used_total_mib"])
            writer.writeheader()
            writer.writerows(self.rows)
        gpu = [int(r["gpu_used_total_mib"].split(",")[0]) for r in self.rows if r["gpu_used_total_mib"]]
        return {"samples": len(self.rows), "min_free_ram_gb": min((r["free_ram_gb"] for r in self.rows), default=None),
                "peak_ollama_gb": max((r["ollama_gb"] for r in self.rows), default=None), "peak_gpu_used_mib": max(gpu, default=None)}


def archive_jobs(root: Path, ids: list[str], dest: Path) -> list[str]:
    """MOVE the benchmark jobs' provisional/rejected/checkpoint/diagnostic files and state entries into dest (evidence kept, nothing deleted)."""
    from i_found_a_career import batch_scoring as bs
    moved = []
    dest.mkdir(parents=True, exist_ok=True)
    base = Path(root) / bs.PROVISIONAL_DIR
    for job_id in ids:
        for folder in (base, base / "_rejected", base / bs.CHECKPOINT_DIR.name, base / bs.CHECKPOINT_DIR.name / "_invalidated", base / bs.DIAGNOSTIC_DIR.name):
            if folder.is_dir():
                for f in folder.glob(f"{job_id}*.json"):
                    target = dest / folder.relative_to(base) / f.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    f.replace(target)
                    moved.append(str(target))
    state = bs.load_state(root)
    taken = {i: state["jobs"].pop(i) for i in ids if i in state["jobs"]}
    bs.save_state(root, state)
    (dest / "state_entries.json").write_text(json.dumps(taken, indent=1), encoding="utf-8")
    return moved


def preconditions(root: Path, min_free_gb: float) -> list[str]:
    from i_found_a_career import batch_scoring as bs
    from i_found_a_career import local_search as ls
    from i_found_a_career import model_client as mc
    problems = []
    if bs.approved_scope(root) not in ("pilot", "all"):
        problems.append("no approval file for scope pilot")
    if ls.lock_is_held(root):
        problems.append("the local search is running")
    try:
        running = bs.protected_processes()
        if running:
            problems.append("protected work is running: " + "; ".join(running))
    except mc.ModelUnavailable as exc:
        problems.append(str(exc))
    free = mc.rp.free_ram_gb()
    if free < min_free_gb:
        problems.append(f"free RAM {free:.2f} GB is below the benchmark minimum {min_free_gb} GB")
    try:
        client = mc.make_client(root)
        client.preflight()
        loaded = client.loaded_models()
        if loaded:
            problems.append("a model is already loaded: " + ", ".join(loaded))
    except mc.ModelUnavailable as exc:
        problems.append(str(exc))
    return problems


def run_arm(root: Path, name: str, ids: list[str], group: int, hold: bool, outdir: Path, keep_alive: str) -> dict:
    from i_found_a_career import batch_scoring as bs
    from i_found_a_career import model_client as mc
    client = mc.make_client(root)
    log_start = OLLAMA_LOG.stat().st_size if OLLAMA_LOG.is_file() else 0
    sampler = Sampler(outdir / f"{name}_samples.csv", mc.rp.free_ram_gb)
    client.keep_alive_override = keep_alive if hold else None
    started = time.time()
    sampler.start()
    try:
        summary = bs.run(root, client, ids, require_approval="pilot", group_size=group, hold_models=hold)
    finally:
        client.keep_alive_override = None
        wall = time.time() - started
        resources = sampler.finish()
    lines = []
    if OLLAMA_LOG.is_file():
        with open(OLLAMA_LOG, "rb") as fh:
            fh.seek(log_start)
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    calls = parse_ollama_log(lines)
    results = {}
    for job_id in ids:
        record = bs.load_provisional(root, job_id)
        state = bs.load_state(root)["jobs"].get(job_id, {})
        results[job_id] = {"outcome": "provisional" if record else state.get("state", "none"), "score": (record or {}).get("match", {}).get("score"),
                           "reason": state.get("reason", "")[:200]}
    validated = sum(1 for r in results.values() if r["outcome"] == "provisional")
    out = {"arm": name, "group_size": group, "hold_models": hold, "keep_alive": keep_alive if hold else "gateway default (0)", "run": summary,
           "residency": "in-memory per-call override; no file edited" if hold else "none", "wall_seconds": round(wall, 1), "validated_jobs": validated,
           "validated_jobs_per_minute": round(validated / (wall / 60), 3) if wall else 0, "model_calls": len(calls),
           "retries": max(0, len(calls) - 2 * len(ids)), "calls": calls, "resources": resources, "results": results}
    (outdir / f"{name}_summary.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    archive_jobs(root, ids, outdir / f"{name}_evidence")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--min-free-gb", type=float, default=4.0)
    ap.add_argument("--keep-alive", default="2m")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    from i_found_a_career import batch_scoring as bs
    ids = [r["job_id"] for r in bs.select_pilot(ROOT)][: args.jobs]
    problems = preconditions(ROOT, args.min_free_gb)
    print(json.dumps({"jobs": ids, "preconditions_failed": problems}, indent=1))
    if args.dry_run or problems:
        return 1 if problems else 0
    outdir = ROOT / "07_agent_logs" / "benchmark" / time.strftime("%Y%m%d_%H%M%S")
    outdir.mkdir(parents=True, exist_ok=True)
    arms = [run_arm(ROOT, "A_alternation", ids, 1, False, outdir, args.keep_alive), run_arm(ROOT, "B_groups_of_3", ids, 3, True, outdir, args.keep_alive)]
    diff = [{"job": j, "A": arms[0]["results"][j], "B": arms[1]["results"][j]} for j in ids if arms[0]["results"][j] != arms[1]["results"][j]]
    (outdir / "comparison.json").write_text(json.dumps({"arms": [{k: v for k, v in a.items() if k not in ("calls", "results")} for a in arms], "per_job_differences": diff}, indent=1), encoding="utf-8")
    print(json.dumps({"folder": str(outdir), "A": {k: arms[0][k] for k in ("wall_seconds", "validated_jobs", "validated_jobs_per_minute", "model_calls", "retries")},
                      "B": {k: arms[1][k] for k in ("wall_seconds", "validated_jobs", "validated_jobs_per_minute", "model_calls", "retries")}, "differences": len(diff)}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
