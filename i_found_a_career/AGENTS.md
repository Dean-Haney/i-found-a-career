# Start here (any coding tool or model working on I Found a Career)

1. `REQUIREMENTS.md`: what the product must do.
2. `00_profile/verified_experience.json`: the only facts about the person. Never add to them.
3. `00_profile/work_preferences.json`: the one record of what and where to search.
4. `config/pre_application_scoring_rubric.txt` and `00_profile/prohibited_claims.json`: how to score, and what never to claim.
5. `config/defaults/reviewed_examples.default.json` and `00_profile/reviewed_examples/`: approved judgement examples.

Run the tests before saying anything works. Never delete job, application or history records. Never publish anything under
`00_profile`, `03_job_queue`, `APPLIED` or `config/*.json`.
The app's own model calls get these files from the program; a model does not read your disk by itself.
