# Outreach Agent

An agent that runs PhD outreach end to end: it finds professors whose work fits your interests, reads their recent papers, drafts a short personal email for each, sends approved emails at 08:00 in the professor's own time zone, and tracks replies.

You stay in control. Nothing is sent until you approve it, and automatic sending is off by default.

## What it does

- **Finds professors.** Searches OpenAlex for researchers matching your topics, then finds official contact emails through ORCID and faculty pages.
- **Researches them.** Pulls each professor's recent papers so every email quotes a real title.
- **Drafts emails.** Claude writes a 90 to 140 word email from your profile. A checker rejects drafts with invented paper titles, banned phrases or the wrong length.
- **Sends at the right time.** Approved emails go out Monday to Thursday in each professor's local morning, with daily caps per country and per university.
- **Tracks replies.** Checks your inbox through IMAP, marks replies, auto-replies and bounces, and never emails the same address twice.
- **Control panel and chat.** A local web panel (and an Android app) shows the pipeline, the send plan and replies, with a chat copilot that can search, edit drafts and change settings when you ask.
- **Two runners, one state.** A Mac copy and an optional GitHub Actions copy share state through the repository and merge changes safely.

## Stack

Python 3.9+ using only the standard library (no pip installs), plain HTML/JS for the panel, the Claude API for drafting and chat, OpenAlex and ORCID for discovery, Gmail SMTP/IMAP for mail.

## Setup

1. Fill in `mailer/PROFILE.md` with your background.
2. Edit `mailer/config.json`: `sender_email`, `sender_name`, `signature`, and your topics under `interests`.
3. Put your CV in `mailer/cv/`, named as in `cv_by_country`.
4. Start the panel: `cd mailer && python3 app.py`, then open http://127.0.0.1:8765.
5. In **Settings**, save your Claude API key and a Gmail App Password. They are stored in the macOS Keychain, never in this repository.

On macOS, `mailer/panel.sh start` keeps the panel running in the background.

## Safety

- No keys, passwords or personal data are stored in this repository. Secrets come only from environment variables or the macOS Keychain.
- Automatic sending is **off** until you turn it on in the panel.
- The GitHub Actions workflow runs only when started by hand; add a `schedule` block once your repository secrets are set.
- The included tracker row (`Ada Example`, `example.edu`) is fictional sample data.
