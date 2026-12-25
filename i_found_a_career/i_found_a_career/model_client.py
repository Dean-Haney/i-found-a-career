"""Model access for the one-click package builder. Three explicit modes, chosen in config/agent_config.json -> "model_access":

  manual  the default when nothing is configured: no model is called; the existing copy-prompt / paste-JSON handoff is used.
  direct  this app talks to a loopback Ollama itself with the two named models and its OWN explicit resource policy
          (quiet hours, minimum free RAM, call timeouts, context sizes). For standalone installs.
  hq      this app asks the Thinking Cap AI gateway (through THE_MACHINE ... career_bridge.py) which owns the model assignment,
          quiet hours, allowed models, context size and timeouts for machine "career_services".

There is NO fallback between modes, models or providers. A refusal or failure is raised with its specific reason. Nothing paid is reachable.
"""
from __future__ import annotations

import json
import sys
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import requests

from . import resource_policy as rp
from .storage import read_json, write_json_atomic

ROLES = ("build", "audit")
ALLOWED_MODELS = {"qwen3.5:4b", "llama3.1:8b"}
DEFAULTS = {"models": {"build": "qwen3.5:4b", "audit": "llama3.1:8b"}, "num_ctx": {"build": 16384, "audit": 12288},
            "timeout_s": {"build": 600, "audit": 300}, "min_free_ram_gb": 2.0, "hard_stop_free_ram_gb": 1.0,
            "lock_wait_s": 600, "ram_settle_s": 45, "ollama_url": "http://127.0.0.1:11434"}


class ModelUnavailable(RuntimeError):
    """Model access is not usable (not configured, refused by policy, failed). The message names the specific blocker."""


@dataclass
class Completion:
    text: str
    model: str
    seconds: float
    prompt_tokens: int = 0
    output_tokens: int = 0
    mode: str = ""
    notes: list[str] = field(default_factory=list)


def load_access(root: Path) -> dict:
    path = root / "config" / "agent_config.json"
    try:
        config = read_json(path) if path.is_file() else {}
    except (OSError, ValueError):
        config = {}
    access = dict(config.get("model_access") or {})
    access.setdefault("mode", "manual")
    return access


def _merged(access: dict, key: str):
    base = DEFAULTS[key]
    return {**base, **(access.get(key) or {})} if isinstance(base, dict) else access.get(key, base)


def _check_models(models: dict) -> None:
    for role in ROLES:
        if models.get(role) not in ALLOWED_MODELS:
            raise ModelUnavailable(f"model_access.models.{role} = {models.get(role)!r} is not one of the two approved local models "
                                   f"{sorted(ALLOWED_MODELS)}; nothing was called and nothing was substituted")
    if models["build"] == models["audit"]:
        raise ModelUnavailable("the builder and the auditor must be two different models")


def _loopback(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1") or parts.username or parts.password:
        raise ModelUnavailable(f"model_access.ollama_url must be http on loopback only, got {url!r}")
    return f"http://{parts.hostname if ':' not in parts.hostname else '[' + parts.hostname + ']'}:{parts.port or 11434}"


class _RamWatch(threading.Thread):
    """Samples free RAM during a call; sets `reason` when it falls below the hard stop."""

    def __init__(self, hard_stop_gb: float, sample: Callable[[], float]):
        super().__init__(daemon=True)
        self.hard_stop, self.sample, self.reason, self.min_free = hard_stop_gb, sample, "", 1e9
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            try:
                free = self.sample()
                self.min_free = min(self.min_free, free)
                if free < self.hard_stop:
                    self.reason = f"free RAM fell to {free:.2f} GB (hard stop {self.hard_stop} GB); the call was stopped"
            except Exception as exc:
                self.reason = f"memory sampler failed ({type(exc).__name__}); the call was stopped"
            self.stop.wait(1.0)


class _Residency:
    """Shared by both clients. loaded_models() is read-only; unload_model() unloads ONE named model and refuses any model that is not in
    allow_resident, so a caller can only release a model it has declared it is holding. It never touches another model."""
    allow_resident: frozenset = frozenset()

    def loaded_models(self) -> list[str]:
        url = getattr(self, "url", None) or getattr(self, "ollama_url", None)
        try:
            return [m.get("name", "?") for m in self._http.get(f"{url}/api/ps", timeout=10).json().get("models", [])]
        except (requests.RequestException, ValueError) as exc:
            raise ModelUnavailable(f"Cannot read which models are loaded ({type(exc).__name__}); stopping rather than guessing.") from None

    def model_parameters(self, name: str) -> dict:
        """The model's OWN default sampling parameters (read-only /api/show), e.g. {"temperature": 1.0, "presence_penalty": 1.5}. {} when unreadable;
        recorded as evidence of the effective settings, never used to change them."""
        url = getattr(self, "url", None) or getattr(self, "ollama_url", None)
        try:
            text = self._http.post(f"{url}/api/show", json={"model": name}, timeout=15).json().get("parameters", "") or ""
        except (requests.RequestException, ValueError, AttributeError):
            return {}
        out = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    out[parts[0]] = float(parts[1])
                except ValueError:
                    pass
        return out

    def model_digests(self, names) -> dict:
        """Resolved content digest of each named model, read-only from /api/tags. A name that is not installed, or an unreadable answer, is an
        explicit error: a checkpoint must not be tied to a name that could be pointing at a different model."""
        url = getattr(self, "url", None) or getattr(self, "ollama_url", None)
        try:
            listed = {m.get("name"): m.get("digest") for m in self._http.get(f"{url}/api/tags", timeout=10).json().get("models", [])}
        except (requests.RequestException, ValueError) as exc:
            raise ModelUnavailable(f"Cannot read the installed model digests ({type(exc).__name__}); stopping rather than guessing.") from None
        out = {}
        for name in names:
            digest = listed.get(name) or listed.get(f"{name}:latest")
            if not digest:
                raise ModelUnavailable(f"Model {name!r} is not installed or has no digest; stopping.")
            out[name] = digest
        return out

    def unload_model(self, model: str) -> None:
        if model not in self.allow_resident:
            raise ModelUnavailable(f"Refusing to unload {model!r}: this run did not declare it is holding that model.")
        url = getattr(self, "url", None) or getattr(self, "ollama_url", None)
        try:
            self._http.post(f"{url}/api/generate", json={"model": model, "keep_alive": 0}, timeout=60)
        except requests.RequestException as exc:
            raise ModelUnavailable(f"Could not unload {model} ({type(exc).__name__}).") from None


class DirectClient(_Residency):
    mode = "direct"

    def __init__(self, access: dict, *, now=None, free_ram=rp.free_ram_gb, session=None):
        self.access = access
        self.models = _merged(access, "models")
        self.num_ctx = _merged(access, "num_ctx")
        self.timeout_s = _merged(access, "timeout_s")
        self.url = _loopback(access.get("ollama_url", DEFAULTS["ollama_url"]))
        self.min_free = float(access.get("min_free_ram_gb", DEFAULTS["min_free_ram_gb"]))
        self.hard_stop = float(access.get("hard_stop_free_ram_gb", DEFAULTS["hard_stop_free_ram_gb"]))
        self.lock_wait = float(access.get("lock_wait_s", DEFAULTS["lock_wait_s"]))
        self.lock_path = access.get("lock_path")
        self.ram_settle_s = float(access.get("ram_settle_s", DEFAULTS["ram_settle_s"]))
        self._now, self._free_ram, self._http = now, free_ram, session or requests
        _check_models(self.models)

    def preflight(self) -> None:
        """Every refusal reason that can be known before a call. Raises ModelUnavailable; never calls a model."""
        try:
            reason = rp.quiet_hours_reason(rp.load_quiet_hours(self.access), self._now)
            if reason:
                raise ModelUnavailable(reason)
            free = rp.settled_free_ram_gb(self._free_ram, self.min_free, self.ram_settle_s)
        except rp.PolicyRefusal as exc:
            raise ModelUnavailable(str(exc)) from None
        if free < self.min_free:
            raise ModelUnavailable(f"Only {free:.1f} GB of RAM is free (need {self.min_free} GB, waited up to {self.ram_settle_s:.0f}s for memory to settle). Close programs and try again; nothing was called.")
        try:
            loaded = self._http.get(f"{self.url}/api/ps", timeout=10).json().get("models", [])
        except (requests.RequestException, ValueError) as exc:
            raise ModelUnavailable(f"Ollama is not reachable at {self.url} ({type(exc).__name__}). Start Ollama; nothing was called.") from None
        loaded = [m for m in loaded if m.get("name") not in self.allow_resident]       # only a model THIS run is holding on purpose (benchmark grouping)
        if loaded:
            raise ModelUnavailable("Another program is using a local model right now (" + ", ".join(m.get("name", "?") for m in loaded)
                                   + "). Wait for it to finish; nothing was called.")

    def complete(self, role: str, prompt: str, *, job_id: str = "", on_tick: Callable[[int], None] | None = None, temperature: float | None = None) -> Completion:
        # Direct mode already sends temperature 0.2 on every call; the argument exists so scoring code can call both clients the same way.
        if role not in ROLES:
            raise ModelUnavailable(f"unknown model role {role!r}")
        self.preflight()
        model = self.models[role]
        body = {"model": model, "prompt": prompt, "stream": True, "think": False, "keep_alive": 0,
                "options": {"num_ctx": int(self.num_ctx[role]), "temperature": 0.2}}
        if role == "audit":
            body["format"] = "json"      # measured: constrained decoding made the 4B writer echo the schema instead of filling it, so the writer stays free-form
        watch = _RamWatch(self.hard_stop, self._free_ram)
        started = time.monotonic()
        text, final = [], {}
        try:
            with rp.model_lock(self.lock_path, self.lock_wait):
                watch.start()
                with self._http.post(f"{self.url}/api/generate", json=body, stream=True, timeout=(10, 60)) as resp:
                    if resp.status_code != 200:
                        raise ModelUnavailable(f"Ollama refused the {role} call (HTTP {resp.status_code}): {resp.text[:300]}")
                    for line in resp.iter_lines():
                        if watch.reason:
                            raise ModelUnavailable(watch.reason)
                        if time.monotonic() - started > float(self.timeout_s[role]):
                            raise ModelUnavailable(f"The {role} call exceeded {self.timeout_s[role]}s and was stopped.")
                        if not line:
                            continue
                        chunk = json.loads(line)
                        text.append(chunk.get("response", ""))
                        if on_tick:
                            on_tick(len(text))
                        if chunk.get("done"):
                            final = chunk
                            break
        except rp.PolicyRefusal as exc:
            raise ModelUnavailable(str(exc)) from None
        except (requests.RequestException, ValueError) as exc:
            raise ModelUnavailable(f"The {role} call to {model} failed ({type(exc).__name__}: {exc})") from None
        finally:
            watch.stop.set()
        if watch.reason:
            raise ModelUnavailable(watch.reason)
        if not final.get("done"):
            raise ModelUnavailable(f"The {role} model ({model}) returned no complete response.")
        return Completion("".join(text), model, time.monotonic() - started, int(final.get("prompt_eval_count", 0)),
                          int(final.get("eval_count", 0)), "direct", [f"min free RAM {watch.min_free:.2f} GB"])


class HqClient(_Residency):
    """Asks the HQ AI gateway through career_bridge.py (run by the HQ interpreter). HQ decides model, quiet hours and context size."""
    mode = "hq"

    def __init__(self, root: Path, access: dict, *, free_ram=rp.free_ram_gb, runner=subprocess.Popen, now=None, session=None):
        hq = access.get("hq") or {}
        self.machine_config = hq.get("machine_config")
        self.ollama_url = _loopback(access.get("ollama_url", DEFAULTS["ollama_url"]))
        self._now, self._http = now, session or requests
        self.python, self.bridge = hq.get("python"), hq.get("bridge")
        if not self.python or not self.bridge or not Path(self.python).is_file() or not Path(self.bridge).is_file():
            raise ModelUnavailable("HQ mode needs model_access.hq.python (HQ's interpreter) and model_access.hq.bridge (career_bridge.py), "
                                   "and both files must exist. Nothing was called.")
        self.root, self._free_ram, self._run = root, free_ram, runner
        self.hard_stop = float(access.get("hard_stop_free_ram_gb", DEFAULTS["hard_stop_free_ram_gb"]))
        self.min_free = float(access.get("min_free_ram_gb", DEFAULTS["min_free_ram_gb"]))
        self.ram_settle_s = float(access.get("ram_settle_s", DEFAULTS["ram_settle_s"]))
        self.timeout_s = _merged(access, "timeout_s")
        self.models = _merged(access, "models")
        self.session = None                  # benchmark only: the open model-lock session, if any (production runs never set it)
        self.cancel_event = None             # set by the session at its deadline: the in-flight call is stopped and no new one starts
        self.keep_alive_override = None      # benchmark only: a duration such as "2m", passed to the bridge for THIS call's environment, never written to a file
        self.ids_path = root / "10_agent_tasks" / "hq_job_ids.json"
        self._ids_lock = threading.Lock()

    def job_number(self, job_id: str) -> int:
        """Stable integer for the gateway (its job_id is an integer used in file names): allocated once per Career job id and persisted."""
        with self._ids_lock:
            table = read_json(self.ids_path) if self.ids_path.is_file() else {"next": 700000, "ids": {}}
            if job_id not in table["ids"]:
                table["ids"][job_id] = table["next"]
                table["next"] += 1
                write_json_atomic(self.ids_path, table)
            return table["ids"][job_id]

    def preflight(self) -> None:
        """Early, friendly refusals. The HQ gateway re-checks quiet hours itself on every call; that check is the authoritative one."""
        try:
            machine = Path(self.machine_config) if self.machine_config else Path(self.bridge).parents[3] / "config" / "machine.json"
            reason = rp.quiet_hours_reason(rp.load_quiet_hours({"quiet_hours_from": str(machine)}), self._now)
            if reason:
                raise ModelUnavailable(reason)
            free = rp.settled_free_ram_gb(self._free_ram, self.min_free, self.ram_settle_s)
        except rp.PolicyRefusal as exc:
            raise ModelUnavailable(str(exc)) from None
        if free < self.min_free:
            raise ModelUnavailable(f"Only {free:.1f} GB of RAM is free (need {self.min_free} GB, waited up to {self.ram_settle_s:.0f}s for memory to settle); nothing was called.")
        try:
            loaded = self._http.get(f"{self.ollama_url}/api/ps", timeout=10).json().get("models", [])
        except (requests.RequestException, ValueError) as exc:
            raise ModelUnavailable(f"Ollama is not reachable at {self.ollama_url} ({type(exc).__name__}). Start Ollama; nothing was called.") from None
        loaded = [m for m in loaded if m.get("name") not in self.allow_resident]       # only a model THIS run is holding on purpose (benchmark grouping)
        if loaded:
            raise ModelUnavailable("Another program is using a local model right now (" + ", ".join(m.get("name", "?") for m in loaded)
                                   + "). Wait for it to finish; nothing was called.")

    def open_session(self, models, *, cancel=None, max_hold_seconds: float = 1200.0, wait_seconds: float = 60.0):
        """Grouped residency (benchmark only). Returns a session context that holds the shared model lock for a whole group; the calls this client makes
        inside it carry the session's token to the bridge. The module that implements it is HQ's own model_lock.py, loaded from beside the bridge, so
        there is one implementation of the record format."""
        import importlib.util
        path = Path(self.bridge).with_name("model_lock.py")
        spec = importlib.util.spec_from_file_location("hq_model_lock", path)
        if not path.is_file() or spec is None:
            raise ModelUnavailable(f"The shared model-lock module is missing beside the bridge ({path}); grouped residency is refused.")
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("hq_model_lock", module)
        spec.loader.exec_module(module)
        held = frozenset(models)

        def confirm_idle() -> bool:
            """Unload exactly the models this session declared, then confirm none of them is still loaded (bounded)."""
            self.allow_resident = held
            for name in held:
                self.unload_model(name)
            end = time.monotonic() + 30
            while time.monotonic() < end:
                if not held & set(self.loaded_models()):
                    return True
                time.sleep(0.5)
            return False
        session = module.Session(None, machines=["career_services"], purposes=list(ROLES), models=sorted(held), max_hold_seconds=max_hold_seconds,
                                 wait_seconds=wait_seconds, cancel=cancel, confirm_idle=confirm_idle)
        outer = self

        class Scoped:
            """Wraps the session so the client knows it is active and shares its cancellation event."""
            report = property(lambda self_: session.report)
            cancelled = property(lambda self_: session.cancelled)

            def __enter__(self_):
                session.__enter__()
                outer.session, outer.cancel_event = session, session.cancelled
                return self_

            def __exit__(self_, *exc):
                try:
                    session.close()
                finally:
                    outer.session = outer.cancel_event = None
                return False
        return Scoped()

    def complete(self, role: str, prompt: str, *, job_id: str = "", on_tick=None, temperature: float | None = None) -> Completion:
        """temperature (0 to 0.5) is for scoring requests only: it travels in this one request, the gateway honours it only for the purposes listed in
        ai.machine_allow_temperature, and every caller that does not pass it (application building, ordinary audits) behaves exactly as before."""
        if role not in ROLES:
            raise ModelUnavailable(f"unknown model role {role!r}")
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise ModelUnavailable("The model-lock session was cancelled or reached its deadline; no new call is started.")
        self.preflight()
        delegated = {}
        if self.session is not None:
            try:
                delegated = self.session.admit()
            except Exception as exc:
                raise ModelUnavailable(f"The model-lock session refused this call: {exc}") from None
        try:
            return self._complete_locked(role, prompt, job_id, delegated, temperature)
        finally:
            if self.session is not None:
                self.session.call_finished()

    def _complete_locked(self, role: str, prompt: str, job_id: str, delegated: dict, temperature: float | None = None) -> Completion:
        request = {"machine": "career_services", "purpose": role, "job_id": self.job_number(job_id or "adhoc"), "prompt": prompt}
        if temperature is not None:
            request["temperature"] = float(temperature)
        payload = json.dumps(request)
        started = time.monotonic()
        proc = self._run([self.python, "-I", self.bridge], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8",
                         env={**__import__("os").environ, "CAREER_PARENT_PID": str(__import__("os").getpid()),
                              **({"CAREER_KEEP_ALIVE_OVERRIDE": str(self.keep_alive_override)} if self.keep_alive_override else {}), **delegated})
        watch = _RamWatch(self.hard_stop, self._free_ram)
        result = {}

        def talk():
            result["out"], result["err"] = proc.communicate(payload)
        worker = threading.Thread(target=talk, daemon=True)
        worker.start()
        watch.start()
        try:
            while worker.is_alive():
                worker.join(1.0)
                cancelled = self.cancel_event is not None and self.cancel_event.is_set()
                if watch.reason or cancelled or time.monotonic() - started > float(self.timeout_s[role]) + 30:
                    proc.kill()
                    worker.join(5)
                    raise ModelUnavailable(watch.reason or ("The session deadline was reached; the in-flight call was cancelled." if cancelled
                                                            else f"The HQ {role} call exceeded its deadline and was stopped."))
        finally:
            watch.stop.set()
        try:
            data = json.loads((result.get("out") or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise ModelUnavailable(f"The HQ gateway bridge returned no usable answer: {(result.get('err') or '')[-300:]}") from None
        if not data.get("ok"):
            raise ModelUnavailable(f"The HQ gateway refused or failed the {role} call: {data.get('error')}")
        return Completion(data["text"], data.get("model", ""), time.monotonic() - started, mode="hq", notes=[f"via {data.get('provider')}"] + ([f"temperature={temperature}"] if temperature is not None else []))


def make_client(root: Path, access: dict | None = None, **kwargs):
    access = access if access is not None else load_access(root)
    mode = access.get("mode", "manual")
    if mode == "direct":
        return DirectClient(access, **kwargs)
    if mode == "hq":
        return HqClient(root, access, **kwargs)
    raise ModelUnavailable("Automatic building is not configured (model_access.mode is 'manual'). Use the manual GPT handoff, "
                           "or set model_access.mode to 'direct' or 'hq' in config/agent_config.json.")
