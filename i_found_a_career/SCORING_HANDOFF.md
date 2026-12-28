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
