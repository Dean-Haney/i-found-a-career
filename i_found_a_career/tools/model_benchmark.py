"""Phase 0 capacity benchmark for the application-package workload (Qwen builds, Llama audits).

Safety properties (each is enforced in code, not by convention):
  * Refuses to run inside quiet hours when a machine config is supplied (default: this installation's HQ config).
  * Strictly sequential: aborts before a call if ANY model is already loaded in Ollama (another client is using it).
  * Samples free RAM and GPU memory about once a second; aborts the call on resource pressure.
  * Talks only to a loopback Ollama and only to the two named models. No hosted or paid provider exists here.
  * Inputs are synthetic (tools/synthetic_fixture.py). No real profile, job or document is read.
The stop thresholds below are SAFETY STOPS chosen for this benchmark; they are not claims about usable capacity.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from i_found_a_career.models import PreparationResult  # noqa: E402
from i_found_a_career.preparation_queue import _build_prompt, _normalize_markdown_json, _validate_sources  # noqa: E402
from i_found_a_career.prompt_rules import default_rules  # noqa: E402
import synthetic_fixture as fx  # noqa: E402

OLLAMA = "http://127.0.0.1:11434"
ALLOWED = {"qwen": "qwen3.5:4b", "llama": "llama3.1:8b"}
DEFAULT_MACHINE_CONFIG = ROOT.parents[1] / "config" / "machine.json"


class _MemStatus(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong), ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]


def free_ram_gb() -> float:
    s = _MemStatus(); s.dwLength = ctypes.sizeof(s)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s))
    return s.ullAvailPhys / 2**30


def gpu_mib() -> tuple[int, int]:
    out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.free", "--format=csv,noheader,nounits"],
                         capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
    used, free = (int(x) for x in out.split(","))
    return used, free


def _local_now(tz_name: str, now_utc: datetime | None = None) -> datetime:
    """Local wall-clock time in tz_name. Uses zoneinfo when the tz database exists; otherwise the US Pacific DST rule
    (same rule as i_found_a_career.storage.pacific_date). Any other zone without a database raises (the gate then refuses)."""
    from datetime import timedelta, timezone
    utc = now_utc or datetime.now(timezone.utc)
    try:
        return utc.astimezone(ZoneInfo(tz_name))
    except Exception:
        if tz_name != "America/Los_Angeles":
            raise RuntimeError(f"no tz database for {tz_name}")
    def nth_sunday(year, month, n):
        first = datetime(year, month, 1, tzinfo=timezone.utc)
        return 1 + ((6 - first.weekday()) % 7) + 7 * (n - 1)
    y = utc.year
    start = datetime(y, 3, nth_sunday(y, 3, 2), 10, tzinfo=timezone.utc)
    end = datetime(y, 11, nth_sunday(y, 11, 1), 9, tzinfo=timezone.utc)
    return (utc + timedelta(hours=-7 if start <= utc < end else -8)).replace(tzinfo=None)


def in_quiet_hours(config_path: Path, now_utc: datetime | None = None) -> str:
    """Return a reason string if quiet hours apply now, else ''. Same rule as the HQ config: local window, weekdays only."""
    quiet = json.loads(config_path.read_text(encoding="utf-8-sig")).get("quiet_hours") or {}
    if not quiet:
        return ""
    now = _local_now(quiet["timezone"], now_utc)
    if quiet.get("weekdays_only", True) and now.weekday() >= 5:
        return ""
    hhmm = now.strftime("%H:%M")
    return f"quiet hours {quiet['start']}-{quiet['end']} {quiet['timezone']} (now {hhmm})" if quiet["start"] <= hhmm < quiet["end"] else ""


class Sampler(threading.Thread):
    def __init__(self, min_free_ram_gb: float):
        super().__init__(daemon=True)
        self.stop_event = threading.Event(); self.abort_reason = ""
        self.min_ram = 1e9; self.peak_vram = 0; self.min_vram_free = 10**9; self.min_free_ram_gb = min_free_ram_gb

    def run(self):
        while not self.stop_event.is_set():
            try:
                ram = free_ram_gb(); used, free = gpu_mib()
                self.min_ram = min(self.min_ram, ram); self.peak_vram = max(self.peak_vram, used); self.min_vram_free = min(self.min_vram_free, free)
                if ram < self.min_free_ram_gb:
                    self.abort_reason = f"free RAM {ram:.2f} GB below stop threshold {self.min_free_ram_gb} GB"
            except Exception as exc:  # sampler problems must not hide as success
                self.abort_reason = f"sampler failure: {exc}"
            self.stop_event.wait(1.0)


def loaded_models() -> list[str]:
    return [m["name"] for m in requests.get(f"{OLLAMA}/api/ps", timeout=10).json().get("models", [])]


def run_call(model: str, prompt: str, num_ctx: int, num_predict: int, fmt: str | None, args) -> dict:
    """One streamed generation under the shared local-model lock (the same lock the HQ gateway and Career take), so this tool never loads a model
    beside another cooperating caller. The 'is another model loaded?' check runs inside the lock. Returns measurements; never raises for model-side failure."""
    from i_found_a_career import resource_policy as rp
    try:
        with rp.model_lock(None, getattr(args, "lock_wait_s", 600.0)):
            return _run_call_locked(model, prompt, num_ctx, num_predict, fmt, args)
    except rp.ModelBusy as exc:
        return {"model": model, "num_ctx": num_ctx, "num_predict": num_predict, "format": fmt, "prompt_chars": len(prompt), "ok": False,
                "error": f"refused: {exc}", "output": ""}


def _run_call_locked(model: str, prompt: str, num_ctx: int, num_predict: int, fmt: str | None, args) -> dict:
    rec = {"model": model, "num_ctx": num_ctx, "num_predict": num_predict, "format": fmt, "prompt_chars": len(prompt),
           "ok": False, "error": "", "output": ""}
    other = loaded_models()
    if other:
        rec["error"] = f"refused: another model is loaded ({other}); strictly sequential, another client may be using Ollama"
        return rec
    if free_ram_gb() < args.min_free_ram_gb:
        rec["error"] = f"refused: free RAM {free_ram_gb():.2f} GB below {args.min_free_ram_gb} GB"
        return rec
    sampler = Sampler(args.min_free_ram_gb); sampler.start()
    body = {"model": model, "prompt": prompt, "stream": True, "keep_alive": 0,
            "options": {"num_ctx": num_ctx, "num_predict": num_predict, "temperature": 0.2}}
    if model == ALLOWED["qwen"]:
        body["think"] = False
    if fmt:
        body["format"] = fmt
    t0 = time.time(); first = None; final = {}; chunks = []; ps_seen = None
    try:
        with requests.post(f"{OLLAMA}/api/generate", json=body, stream=True, timeout=(10, args.read_timeout_s)) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if sampler.abort_reason:
                    rec["error"] = "aborted: " + sampler.abort_reason; break
                if time.time() - t0 > args.wall_cap_s:
                    rec["error"] = f"aborted: wall-time safety cap {args.wall_cap_s}s"; break
                if not line:
                    continue
                d = json.loads(line)
                if d.get("response"):
                    if first is None:
                        first = time.time() - t0
                        try:
                            ps = requests.get(f"{OLLAMA}/api/ps", timeout=10).json().get("models", [])
                            if ps: ps_seen = {"size_bytes": ps[0].get("size"), "size_vram_bytes": ps[0].get("size_vram"), "context_length": ps[0].get("context_length")}
                        except Exception:
                            pass
                    chunks.append(d["response"])
                if d.get("done"):
                    final = d
    except Exception as exc:
        rec["error"] = rec["error"] or f"{type(exc).__name__}: {exc}"
    finally:
        sampler.stop_event.set(); sampler.join(timeout=5)
    wall = time.time() - t0
    ev, evd = final.get("eval_count", 0), final.get("eval_duration", 0)
    rec.update({
        "output": "".join(chunks), "wall_s": round(wall, 1), "time_to_first_token_s": None if first is None else round(first, 1),
        "load_s": round(final.get("load_duration", 0) / 1e9, 1), "prompt_tokens": final.get("prompt_eval_count"),
        "prompt_eval_s": round(final.get("prompt_eval_duration", 0) / 1e9, 1), "output_tokens": ev,
        "output_tokens_per_s": round(ev / (evd / 1e9), 1) if evd else None, "done_reason": final.get("done_reason"),
        "peak_vram_used_mib": sampler.peak_vram, "min_vram_free_mib": sampler.min_vram_free, "min_free_ram_gb": round(sampler.min_ram, 2),
        "loaded_placement": ps_seen, "ok": bool(final) and not rec["error"],
    })
    time.sleep(2)  # let keep_alive=0 unload finish before any next call
    return rec


def build_workloads(small_chars: int, large_chars: int):
    rules = default_rules()
    out = {}
    for name, desc_chars in (("small", small_chars), ("large", large_chars)):
        packet = fx.make_packet(desc_chars)
        prompt = _build_prompt(packet, fx.PROFILE, fx.PREFERENCES, True, rules)
        out[name] = {"packet": packet, "prompt": prompt}
    return out


def audit_prompt(build_prompt_text: str, result_json: str) -> str:
    """Stand-in audit workload: the full build context plus the candidate result. Phase 2 defines the real audit prompt."""
    head = build_prompt_text.split("\nREQUIRED JSON SCHEMA:")[0]
    return ("AUDIT TASK (benchmark stand-in). Compare RESULT with APPROVED FACTUAL PROFILE and CANONICAL JOB PACKET. "
            "Return ONLY a JSON object {\"pass\": true|false, \"issues\": [strings]} listing every claim in RESULT that the "
            "approved facts or the posting do not support.\n\n" + head + "\n\nRESULT:\n" + result_json)


def check_build_output(text: str) -> dict:
    info = {"json_parses": False, "schema_valid": False, "sources_valid": False, "problem": ""}
    try:
        data = json.loads(_normalize_markdown_json(text.strip()))
        info["json_parses"] = True
        result = PreparationResult.model_validate(data)
        info["schema_valid"] = True
        _validate_sources(fx.PROFILE, result)
        info["sources_valid"] = True
    except Exception as exc:
        info["problem"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True); ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--machine-config", default=str(DEFAULT_MACHINE_CONFIG), help="HQ machine.json for quiet hours, or 'none' for a standalone install with its own policy")
    ap.add_argument("--contexts", default="16384,24576"); ap.add_argument("--small-chars", type=int, default=12000); ap.add_argument("--large-chars", type=int, default=24800)
    ap.add_argument("--num-predict", type=int, default=8192); ap.add_argument("--format", default="json")
    ap.add_argument("--min-free-ram-gb", type=float, default=1.0); ap.add_argument("--wall-cap-s", type=int, default=1500); ap.add_argument("--read-timeout-s", type=int, default=600)
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    work = build_workloads(args.small_chars, args.large_chars)
    sizes = {k: len(v["prompt"]) for k, v in work.items()}
    print("synthetic build-prompt sizes (chars):", sizes)
    if args.dry_run:
        return 0
    if args.machine_config.lower() != "none":
        try:
            reason = in_quiet_hours(Path(args.machine_config))
        except Exception as exc:
            print(f"REFUSED: cannot evaluate quiet hours ({exc}); failing closed. Not calling any model."); return 2
        if reason:
            print(f"REFUSED: {reason}. Not calling any model."); return 2
    tags = requests.get(f"{OLLAMA}/api/tags", timeout=10).json()["models"]
    installed = {m["name"] for m in tags}
    for m in ALLOWED.values():
        if m not in installed:
            print(f"REFUSED: required model {m} not installed"); return 3
    fmt = None if args.format.lower() == "none" else args.format
    results = []; log = out / "results.jsonl"

    def record(label, rec, extra=None):
        rec = {"label": label, "at": datetime.now().isoformat(timespec="seconds"), **rec, **(extra or {})}
        print(label, {k: rec.get(k) for k in ("ok", "wall_s", "prompt_tokens", "output_tokens", "output_tokens_per_s", "peak_vram_used_mib", "min_free_ram_gb", "error")})
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        results.append(rec); return rec

    # Control: reproduce the gateway's current 4096 context to show silent truncation of the real-size prompt.
    ctl = run_call(ALLOWED["qwen"], work["small"]["prompt"], 4096, 32, None, args)
    record("control_qwen_ctx4096_small", ctl, {"prompt_chars_sent": sizes["small"]})
    for ctx in (int(c) for c in args.contexts.split(",")):
        for size in ("small", "large"):
            if size == "large" and ctx == int(args.contexts.split(",")[0]):
                continue  # largest prompt only at the larger context(s)
            b = record(f"build_qwen_ctx{ctx}_{size}", run_call(ALLOWED["qwen"], work[size]["prompt"], ctx, args.num_predict, fmt, args))
            b["check"] = check_build_output(b["output"]) if b["ok"] else None
            if b["ok"] and b["check"]["json_parses"]:
                candidate = b["output"]
            else:
                candidate = json.dumps({"synthetic": "fallback result stands in so the audit workload is still measured"})
            ap_prompt = audit_prompt(work[size]["prompt"], candidate)
            record(f"audit_llama_ctx{ctx}_{size}", run_call(ALLOWED["llama"], ap_prompt, ctx, 1024, fmt, args),
                   {"audit_input_was_real_build_output": candidate is b["output"]})
    (out / "summary.json").write_text(json.dumps({"sizes": sizes, "results": [{k: v for k, v in r.items() if k != "output"} for r in results]}, indent=2), encoding="utf-8")
    for r in results:
        (out / f"{r['label']}.output.txt").write_text(r.get("output", ""), encoding="utf-8")
    print("done; results in", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
