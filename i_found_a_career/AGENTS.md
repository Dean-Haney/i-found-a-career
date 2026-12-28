# Start here (any coding tool or model working on I Found a Career)

1. `REQUIREMENTS.md`: what the product must do.
2. `00_profile/verified_experience.json`: the only facts about the person. Never add to them.
3. `00_profile/work_preferences.json`: the one record of what and where to search.
4. `config/pre_application_scoring_rubric.txt` and `00_profile/prohibited_claims.json`: how to score, and what never to claim.
5. `config/defaults/reviewed_examples.default.json` and `00_profile/reviewed_examples/`: approved judgement examples.

Run the tests before saying anything works. Never delete job, application or history records. Never publish anything under
`00_profile`, `03_job_queue`, `APPLIED` or `config/*.json`.
The app's own model calls get these files from the program; a model does not read your disk by itself.

## Completion and handoff contract
- A remaining defect is work to resolve, not a closing disclaimer. Every response or handoff that names unfinished work must include its concrete solution or next executable step, responsible component, blocker if any, and verification needed. Never imply it is fixed by documenting it.
- Keep the outstanding-work ledger in REQUIREMENTS.md current. Distinguish implemented, tested, installed, published, and verified end to end. A commit, passing tests, or a prompt file alone does not prove a connection works.
- Sync & Refresh must be treated as the complete user workflow described in REQUIREMENTS.md. Do not silently stop at unscored imports or skip repair of missing published compensation. Preserve job identity, user decisions, dates, and history; record enrichment provenance and failures.
- Reuse existing adapters, queues, validators and model routing. Never substitute manual per-job chores for approved automation without clearly identifying the blocker and a bounded repair. Do not weaken guards, fabricate pay/scores or publish personal data.
- Reconcile remote repository edits into the authoritative local source before the next release; do not overwrite newer instructions during packaging.
