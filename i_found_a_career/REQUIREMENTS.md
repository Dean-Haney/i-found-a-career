# What I Found a Career must do

Your own job board and application helper on your own computer. No ads, nothing sold. Every weekday at 10:00 it should be
waiting with new jobs you can actually take. A requirement marked (open) is not met yet.

## Once
- Onboarding: résumé, verified experience, then you confirm where to search. A résumé address is only a suggestion.
- One preference record: `00_profile/work_preferences.json`. Change the search area in Settings; never repeat onboarding.

## Every morning
- A scheduled AI search writes scored jobs to the inbox; the app syncs and imports them at 10:00.
- The app's own search adds more. Those are listed apart until scored. Automatic scoring of them is (open).
- Known jobs are not presented as new. Blocked sources are reported, never implied as searched. Zero new jobs is acceptable.

## Geography
- Within the distance, or in a named city or county, or a remote job a resident of your state may take.
- Read residency limits in the description. Remote does not mean worldwide. Travel is a risk, not a location failure.
- Unclear eligibility goes to review. Saved and applied records are never hidden.

## Each job
- Title, employer, location, original link, description, published pay with its period, bonus and schedule when stated.
- "Not listed" only when the posting states no pay. Do not call a capture complete when it was not checked. (Lever pay: met;
  other job sites' separate pay fields: open.)
- A score out of 100 with a recommendation, strengths, gaps and risks, from verified facts only.

## Applying
- Pass, close, save, mark applied, prepare a résumé and cover letter from verified facts, with a manual way when automation fails.
  The app never applies or contacts anyone.

## Keeping what is learned
- Rules live in these files, not in a chat or a model. A corrected mistake becomes a test.
- A judgement example reaches the scoring model only after a person marks it `"approved": true`
  (`00_profile/reviewed_examples/`, private; generic ones in `config/defaults/`). Model output is never a fact by itself.
- Personal profiles, job records and credentials are never published.
- A clean install is checked before the public package is called ready to use. (Passed for V1.14, commit d750c37.)

## Sync & Refresh completion contract
One user action must orchestrate discovery, synchronization, import, eligibility checks, missing-field-only enrichment of incomplete existing records, and validated profile-based scoring for eligible discoveries. Deduplication must not prevent enrichment of an existing job with missing salary or score. Preserve accepted scores unless their replacement is explicitly authorized. Unvalidated outputs remain pending with a recorded reason; never fabricate completion.

Published compensation must be checked in both description and structured source fields. Retain amount/range, currency, period and relevant salary description. Refresh incomplete records through existing source adapters with pacing, retries and an auditable field-level update. No salary is inferred merely to fill a field. Source failure is distinct from confirmed absence of published salary.

Progress includes all stages and pending work, not just discovery. No overlap, duplicate jobs, lost decisions or silent background failures. Keep unresolved eligibility and failed validation separate from the scored shortlist. Detailed diagnostics stay behind the existing information control.

## Outstanding-work ledger — must be resolved and verified
- Existing Lever records with missing compensation: enumerate affected records read-only; use the corrected Lever adapter to recheck them during refresh, update only supported enrichment fields, log old/new values and source evidence, and report repaired/confirmed-not-published/failed counts. The previously reported 156 records are an unverified candidate count, not proof that all contain pay.
- Local discoveries still require manual scoring: wire the existing scoring queue and validators into the refresh lifecycle, checkpoint per-job progress, and validate on a small approved set before bulk operation. The earlier local-model experiments produced no validated scores; they are not a working automatic scoring implementation. Identify a supported execution path and any model/access blocker before claiming this requirement met. No new provider, cost or model switch without authorization.
- Scheduled preferences: verify the saved task reads canonical search_preferences and record the actual preference version read in run evidence. Saving task instructions verifies configuration only; a subsequent run plus successful import verifies execution. Keep generic task templates aligned with the verified deployed contract.
- Public readiness: retain clean-install evidence tied to the released commit; reconcile obsolete open labels when evidence establishes completion.

Do not close a report with only “still manual”, “may be missing” or “connection unfinished”. Include the specific repair, current execution status, and exact remaining verification.

## Missing-field-only repair scope
- Scan every existing job record for missing required information, regardless of discovery source. This is not limited to Lever or newly imported jobs. Use the original posting and a supported source adapter where available.
- Complete records are a no-op for enrichment and scoring: do not fetch them for repair, regenerate existing scores, or rewrite their fields. Separate explicitly authorized availability checks remain a distinct operation.
- For an incomplete record, request only what is needed to recover missing information; fetch the source once where possible. Write only missing fields supported by evidence. Never overwrite populated fields, accepted scores, user decisions, identity, original dates or history as a side effect.
- Distinguish never captured, missing, confirmed not published, temporarily inaccessible, and unsupported source. A legacy “Not listed” without source verification is not proof of absence. Store verification provenance separately.
- Confirmed absence is a completed check, not a reason to retry forever. Failed checks use bounded retry/backoff and retain an actionable reason. Do not invent missing content.
- A missing score may use the validated scoring path only when required evidence is sufficient. An existing valid score is left alone. Report checked, completed, confirmed absent, blocked and pending counts without claiming completion for unresolved records.

## Status of the ledger, 2026-12-28
- Missing pay, scheduled 10:00 import (fixed 2027-01-01): it now asks the posting's source after importing (`inbox.py`,
  `tests/test_import_pay.py`). Not yet seen on a live scheduled run. Verify: the next morning's jobs with published pay show it.
- Full posting for scheduled finds (2027-01-01): import and Sync & Refresh keep the employer's full posting beside the
  summary, and the application packet takes pay found later. Applied to saved records (6 added, 4 unreadable). Not yet seen
  on a live scheduled run. Already-built packages cannot be rebuilt from the app.
- Capture design (2027-01-01): for ChatGPT-found jobs the employer's posting replaces the summary everywhere, whatever its
  length; listing pages are refused; several pay ranges are listed, not dropped; unread postings are logged in
  `07_agent_logs/posting_checks.json` and tried three times; an unsent package can be rebuilt, the old one kept in
  `04_applications/previous/`. Open: 126 of 174 saved ChatGPT jobs still hold a summary (already applied for, removed, blocked or unreadable);
  they are not yet listed apart, closed, or marked stale, and scores made from summaries are not redone.
- Missing pay: built. New jobs are read on entry (`pay.py`); Sync & Refresh fills the rest from the captured text, then from the
  posting's source (`enrich.py`). Only empty pay fields are written, with a backup and a log. Results: filled, confirmed not
  published, unclear (several figures, another currency, one location only, unlabelled), failed (retried after 1, 3 and 7 days).
  Still open: a failed source that answers "not found" usually means the employer removed the posting; marking such jobs closed
  needs the owner's approval because it changes what is listed.
- Missing scores: the app's half is built (`scoring_queue.py`, contract in `SCORING_HANDOFF.md`). NOT connected. Next: add the
  block in `SCORING_HANDOFF.md` to the scheduled task. Verify: a result file arrives and its scores show in the app. Until then
  the jobs read "waiting for scoring". Automatic local scoring remains unproven and unused.
- Automatic package build: works only with 2 GB of memory free and stops if it falls to 1 GB. Open browsers can use that up.
  Second route built: **Have ChatGPT write it** on the Prepare page (`package_queue.py`). NOT connected until the third
  block in `SCORING_HANDOFF.md` is in the scheduled task. Verify: a result file arrives and the package opens in the app.
- Scheduled preferences. The task is reported saved as V5. Verify: the next imported result says V5.

## Where the saved career goals are used
The one source is `00_profile/work_preferences.json` (`target_roles`). `my_career/` is a copy for reading; nothing is read from it.
- App search: every saved goal names a matching title, also where `config/search_settings.json` overrides `role_terms`. Goals
  that no existing query would find are queried too, at most four extra per source. A live search has not run since.
- Scheduled search: `discovery_feedback.json` carries them as `search_preferences.career_goals` (context; the task text decides).
- Scoring: inside the work preferences in the Get Score prompt, and as `career_goals` in the scoring request.
- No keyword number is a match score. Only a validated `pre_application_match` is a score.

## Product standard (2027-01-01)
Reliability is a release requirement. Before publishing, `python tools/release_check.py` must pass: a clean install, then the
whole workflow on the real server with fictional data, then an update and restart.
- Met and tested: a summary is never shown as the posting; removed postings are labelled (the job is not moved); pay is shown or
  its absence explained; a score made from a summary is flagged and can be redone (old score kept); one opening saved twice is
  one row with a warning; an updated app restarts itself when nothing is running; shortlist loads in about 1 s on 917 jobs.
- Open: documents are not built ahead; AI writing and scoring still need a person to carry them (or the scheduled task blocks in
  `SCORING_HANDOFF.md`, not connected); clean install not yet tried on a second computer; online edition needs its own plan.
- Scope `BUILD_SPEC.md` draft 2, steps 1-2: approved and built 2027-01-01 (Archive/Restore, approved wording, strict minimum
  pay off by default, one stale-score rule). Step 3, one real application checked by the owner, is open.

## Capture reliability update (2027-01-01)
- Scheduled discovery summaries are not full employer postings, including legacy snapshots previously marked complete.
- Direct employer-board and USAJOBS API captures remain valid full-source inputs.
- Scores tied to an earlier description remain in history and are visibly marked for review. New package prompts do not copy them as current. Explicit rescoring records the description hash and preserves the previous assessment.
- Preparation requests carry the description hash. Changed evidence rejects the old prompt and answer before document creation.
- Rebuilding an unsent package archives its documents, pending requests, and answers, and closes the old scheduled request. Submitted packages remain protected.
- The ready page warns when an unsent package used a different description.
- Reconciled into the authoritative Windows installation (2027-01-01). The hosted service is not implemented.

- (2027-01-01) One opening is one record: repeats are combined without user action and without warnings; nothing is deleted. Outdated scores are re-requested automatically.
