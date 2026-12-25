# I Found a Career

A job-search workspace that runs on your own Windows computer. You upload your résumé, say what work you want, review the jobs it
finds or that you add, and build a tailored résumé and cover letter from facts you have approved. Nothing is submitted and nobody is
contacted automatically.

## What you need

- Windows 10 or 11 and Python 3.11 or newer.
- Your résumé as a Word (.docx) or text-based PDF file.
- An AI assistant you can copy and paste into (ChatGPT, Claude, Gemini, Grok or another), or optional local models. No particular
  subscription and no paid API key is required. See [AI_SETUP.md](AI_SETUP.md).
- Microsoft Word only if you want the combined cover-letter-and-résumé PDF.

## Install and start

See [SETUP.md](SETUP.md), then [USER_GUIDE.md](USER_GUIDE.md).

## First launch

1. Your name and location (City, State).
2. Upload your résumé.
3. Say what you want: job titles, places, remote or not, pay target, preferred working hours.
4. Check the work history, skills and education suggested from your résumé. Correct or delete anything; nothing is saved as fact yet.
5. Review and approve. Only approved facts are used in applications.

## What the built-in search covers

It reads public job pages that work without a login: Robert Half (needs a U.S. city and state), USAJOBS (federal), CalCareers (only
if you list a California location), and employer job boards that already appear among your saved jobs. It does not search Indeed or
LinkedIn. It is U.S.-oriented and never complete: the app shows which sources were not searched. You can always add a job by hand.

## Privacy

Your profile, résumé, jobs and applications stay in the installation folder. Searching sends your job titles and places to the job
sites searched. Copy-and-paste sends the prompt, which includes your approved facts, to whichever AI company you paste it into.
