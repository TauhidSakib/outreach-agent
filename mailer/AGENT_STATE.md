# How this outreach system works

- `tracker.csv` holds one row per professor. Status moves: new -> researched -> drafted -> approved -> sent -> replied / auto_reply / bounced (or skip, needs_email).
- `research/<id>.txt` holds each professor's verified recent papers; drafts quote only titles found there.
- `drafts/<id>.txt` holds the email body and signature. Only approved drafts are sent, and only while Auto-send is ON.
- Sending: Mon-Thu, in the professor's local morning (`send_window` in config.json), within the daily caps per country and per university.
- Replies are checked every `reply_check_minutes`; an address that already received an email is never emailed again.
- `shared.json` and `deadlines.json` are shared between the Mac copy and the GitHub copy; `mailer/sync.py` merges them.
