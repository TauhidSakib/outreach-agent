#!/bin/bash
# Share this folder with the GitHub copy of the agent (run by launchd every 15 min). Uses smart merging, see mailer/sync.py.
cd "$(dirname "$0")/mailer" || exit 1
/opt/homebrew/bin/python3 sync.py
