# One-click "Build Application Package": setup

Nothing here is needed for the manual copy-prompt / paste-JSON workflow, which stays the default.
The builder never calls a paid service, never submits an application and never contacts anyone.

## What it needs
- Windows, Python 3.11+, Microsoft Word (only for the combined PDF; without Word the package is built and the PDF step reports why it was skipped).
- [Ollama](https://ollama.com) running on this computer (`http://127.0.0.1:11434`) with exactly these two local models:
  `ollama pull qwen3.5:4b` (writes) and `ollama pull llama3.1:8b` (second-opinion auditor).
- About 8 GB of graphics memory and 16 GB of RAM. Calls run one at a time; a build takes roughly 5 to 8 minutes.
- Your own approved profile (`00_profile/verified_experience.json`) and baseline résumé: onboarding creates them. They are private and never published.

## Install from a fresh checkout
```powershell
cd CAREER_SERVICES\i_found_a_career
powershell -ExecutionPolicy Bypass -File .\Install-I-Found-A-Career.ps1     # venv, packages, shipped generic defaults
```
Start it with `Start-I-Found-A-Career.ps1` and complete onboarding.

## Turn the builder on (private `config/agent_config.json`)
Add a `model_access` block. Without it the app stays in manual mode and the Build button is hidden.
Copy `config/examples/model_access.direct.example.json` as a starting point:
```json
"model_access": {
  "mode": "direct",
  "quiet_hours": {"timezone": "America/Los_Angeles", "start": "06:20", "end": "13:15", "weekdays_only": true},
  "min_free_ram_gb": 2.0,
  "hard_stop_free_ram_gb": 1.0
}
```
- `direct`: this app talks to your loopback Ollama itself, with this explicit resource policy. Quiet hours are enforced; if the policy is missing the build refuses.
- `hq`: the app asks the Thinking Cap AI gateway (`THE_MACHINE/.../career_bridge.py`), which owns the models, context sizes, timeouts and quiet hours for machine `career_services` in `config/machine.json`. Needs `hq.python`, `hq.bridge` and `hq.machine_config` paths in the block.
- There is no fallback between modes, models or providers. Only the two models above are accepted. Any other value is refused.

## What protects the run
- Refuses to start inside quiet hours, below the free-RAM floor, or if any model is already loaded in Ollama.
- One model call at a time across this computer through a shared lock (`%LOCALAPPDATA%\thinking_cap\ollama_model.lock`). Programs that do not use the lock cannot be stopped; close them first.
- One build at a time; repeat clicks are rejected; a build interrupted by an app restart is shown as "interrupted", never as "Building".
- Deterministic checks decide whether a package is built. A posting never proves the candidate has a qualification: words such as clearance, licensed, fluent or supervision may be claimed only if your approved profile states them (describing what the employer requires is still allowed). The auditing model is advisory: what it still questions is listed in `AUDIT_NOTES.md` for you to read. Read every letter before using it.
- Automatic edits only remove flagged sentences or competencies, or restore your approved fact text word for word. Each is listed in `audit_report.json`.
- Optional private rules (installation-specific bullet order etc.) go in `config/package_checks.json` (git-ignored). Shipped generic rules are in `config/defaults/package_checks.default.json`.

## Re-check an existing package
```powershell
.\.venv\Scripts\python.exe -m i_found_a_career.revalidate --root . --folder APPLIED\<package folder> [--dry-run]
```
If a problem is found, a corrected copy is written under `<package>\corrected_<time>\` with `revalidation_report.json`. The original is not changed except for one pointer file.

## Checks
`.\.venv\Scripts\python.exe -m unittest discover -s tests` and, with Edge installed and `pip install websockets`, `python tools\browser_check.py`.
`tools\synthetic_e2e.py --mode direct` builds a package from fictional data with the real local models.
