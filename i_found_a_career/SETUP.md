# Setup

## Install, start and stop
1. Install Python 3.11 or newer from [python.org](https://www.python.org/downloads/). Tick **Add python.exe to PATH**.
2. In the downloaded folder, double-click `Install-I-Found-A-Career.cmd`. It needs an internet connection.
3. Open `%USERPROFILE%\I-Found-A-Career` (paste that into File Explorer's address bar) and double-click
   `Start-I-Found-A-Career.cmd`. The app opens in your browser at http://127.0.0.1:8766.
4. Closing the browser tab leaves the app running. To stop it, double-click `Stop-I-Found-A-Career.cmd`.

## Your files (private; never share or commit them)

| File | What it is |
|---|---|
| `00_profile/verified_experience.json` | Facts you approved. Created by first launch. |
| `00_profile/work_preferences.json` | Job titles, places, remote, pay target. Created by first launch; edit it to change your search. |
| `01_baseline_resume/` | Your résumé. |
| `config/agent_config.json` | App settings. |
| `config/search_settings.json` (optional) | Fine control of the search. Any key here replaces the value worked out from your preferences. The keys are listed in `i_found_a_career/search_settings.py`. |

## When it searches

It searches when you press **Sync & Refresh Jobs**. Nothing runs on a timer unless you set that up yourself in Windows Task
Scheduler. "Preferred working hours" in your profile describes the job you want, not when the app runs.

## Google Drive (optional, off by default)

Only needed if something else puts shortlist files in a Drive folder for you. Install Google Drive for desktop and set
`google_drive_inbox` in `config/agent_config.json` to that folder. The app imports files named like
`2026-01-31_morning_shortlist.json`, and writes one file there, `discovery_feedback.json`, listing jobs you already have (company,
title, link and your status) so an outside search can skip them. It deletes nothing in Drive.

## Before publishing a release
`python tools/release_check.py` installs the current code into a temporary folder and drives the whole workflow with fictional
data. It needs Python, Git and an internet connection for the packages. It touches none of your records.
