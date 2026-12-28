# I Found a Career

**From résumé to application, one guided workspace.** A job-search workspace that runs on your own Windows PC: upload your
résumé, set your preferences, find and score openings, build tailored résumés and cover letters with the AI assistant you already
use, and track your applications.

1. **Set up your profile.** Upload your résumé, then correct and approve the work history and skills it suggests.
2. **Choose what you want.** Job titles, places, remote or not, and pay.
3. **Find and score jobs.** Search public job pages or paste in a posting, then have your AI assistant score it against your facts.
4. **Build your documents.** A tailored résumé, a cover letter and interview notes, each marked as a draft for you to check.
5. **Apply and track.** You send the application yourself, then follow it through interviews and follow-ups.

Nothing is submitted and nobody is contacted automatically.

## What you need

- Windows 10 or 11 and Python 3.11 or newer.
- Your résumé as a Word (.docx) or text-based PDF file.
- An AI assistant you can copy and paste into (ChatGPT, Claude, Gemini, Grok or another), or optional local models. No particular
  subscription and no paid API key is required. See [AI_SETUP.md](i_found_a_career/AI_SETUP.md).
- Microsoft Word only if you want the combined cover-letter-and-résumé PDF.

## Install and start

1. Install Python 3.11 or newer from [python.org](https://www.python.org/downloads/) and tick **Add python.exe to PATH**.
2. On this page press the green **Code** button, then **Download ZIP**. Extract it (right-click, **Extract All**).
3. Double-click **Install-I-Found-A-Career.cmd** in the extracted folder.
4. Start and stop the app as described in [README_FIRST.txt](README_FIRST.txt).

Details: [SETUP.md](i_found_a_career/SETUP.md), then [USER_GUIDE.md](i_found_a_career/USER_GUIDE.md).

## First launch

1. Your name, and the City, State where you live.
2. Upload your résumé.
3. Say what you want: job titles, places, remote or not, pay target, preferred working hours.
4. Check the work history, skills and education suggested from your résumé. Correct or delete anything; nothing is saved as fact yet.
5. Review and approve. Only approved facts are used in applications.

## Where to search
The first launch asks for your home ZIP, a distance in straight-line miles, any cities or counties you also want, and whether
you take remote, hybrid or onsite work. Change it later under **Settings**. A job counts if it is within the distance **or** in a
place you added, or is a remote job a resident of your state may take. Unclear ones are listed under **Needs review**. Places come
from U.S. Census files (50 states) and are worked out on your PC. Jobs the built-in search finds are unscored and listed apart
until you score them. What the app must do, including what is not done yet: `i_found_a_career/REQUIREMENTS.md`.

## What the built-in search covers

It reads public job pages that work without a login: Robert Half (needs a U.S. city and state), USAJOBS (federal), CalCareers (only
if you list a California location), and employer job boards that already appear among your saved jobs. It does not search Indeed or
LinkedIn. It is U.S.-oriented and never complete: the app shows which sources were not searched. You can always add a job by hand.

## Privacy

Your profile, résumé, jobs and applications stay in the installation folder. Searching sends your job titles and places to the job
sites searched. When a job is added or prepared, the app may also look up the company name on public web pages to find a recruiting contact. Copy-and-paste sends the prompt, which includes your approved facts, to whichever AI company you paste it into.

## Screenshots

From a test install with an invented person.

![First launch](docs/screenshots/1-experience.png)
![Job list](docs/screenshots/2-shortlist.png)
![Application](docs/screenshots/3-package.png)

## License

No license has been chosen yet, so no permission to copy, change or redistribute is granted.
