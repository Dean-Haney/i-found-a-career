# Scoring the app's own finds through your scheduled AI search

The app writes `scoring_request.json` into the same inbox folder as your shortlist, and reads the answer on the next
**Sync & Refresh** or 10:00 import. Add the block below to the scheduled task, after its existing instructions. It is not
connected until a result file has arrived and its scores show in the app.

```text
SECOND JOB, AFTER THE SHORTLIST: SCORE QUEUED JOBS
Open scoring_request.json in the same Google Drive folder. If it is missing, unreadable, or its "schema" is not
"ifac.scoring_request/1", skip this and say so. Otherwise score EVERY job in "jobs" from its own "description", using the file's
"rubric" and only my verified background above. Do not search for these jobs, do not add them to the shortlist, and do not
invent experience, tools or credentials.
Upload one UTF-8 JSON file named YYYY-MM-DD_scoring_result.json (today's Pacific date) to the same folder:
{"schema": "ifac.scoring_result/1", "request_id": "<copied from the request>", "results": [
  {"job_id": "<copied>", "source_url": "<copied>", "score": 0, "recommendation": "APPLY_FIRST | APPLY | SAVE | PASS",
   "strengths": ["..."], "gaps": ["..."], "risks": ["..."], "rationale": "..."}]}
recommendation follows the score: 88-100 APPLY_FIRST, 75-87 APPLY, 60-74 SAVE, 0-59 PASS.
Copy job_id, source_url and request_id exactly. One result per job. Never change the request file.
```

# Application packages written by your AI search

On a job's **Prepare** page, **Have ChatGPT write it** puts that job and your verified profile in `package_request.json`
in the same inbox folder. Add this block to the same scheduled task. It also runs when you ask for it.

```text
THIRD JOB: WRITE REQUESTED APPLICATION PACKAGES
Open package_request.json in the same Google Drive folder. If it is missing, its "schema" is not
"ifac.package_request/1", or "requests" is empty, skip this silently. Otherwise follow each request's "instructions" exactly.
Use only the facts inside those instructions. Do not submit or send anything to any employer.
Upload one UTF-8 JSON file named YYYY-MM-DD_package_result.json (today's Pacific date; add _2, _3 if that name exists):
{"schema": "ifac.package_result/1", "results": [
  {"request_id": "<copied>", "job_id": "<copied>", "result": <the JSON object the instructions ask for>}]}
Never change the request file.
```
