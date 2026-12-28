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
- A clean install is checked before the public package is called ready to use. (open)
