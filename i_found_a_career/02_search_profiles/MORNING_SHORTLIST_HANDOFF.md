# Morning Job Shortlist one-click handoff

The existing ChatGPT automation remains the only search scheduler. For each job,
it displays a normal source link and a second URL-encoded Markdown link labeled
`Send to I FOUND A CAREER` with this target:

`http://127.0.0.1:8765/handoff?title=TITLE&company=COMPANY&source_url=URL&location=LOCATION&compensation=PAY&requisition=REQ&summary=SHORT_SUMMARY&match_reason=MATCH_REASON`

All parameter values must be percent-encoded, especially the nested source URL.
The local dashboard must be running when the link is clicked. The endpoint is
idempotent by canonical source URL: repeat clicks update sighting history instead
of creating duplicates. On the first handoff only, the local agent attempts to
capture the complete posting text and locks it under
`03_job_queue\records\JOB_ID`. If the source blocks direct access, the scheduler
summary is retained and marked `summary_only`; later sightings never rewrite the
first snapshot.
