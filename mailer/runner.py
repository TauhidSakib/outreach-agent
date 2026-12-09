#!/usr/bin/env python3
"""One 'tick' of the agent, for GitHub Actions (.github/workflows/agent.yml). Safe to run alongside the Mac:
every email is claimed through GitHub before sending, and the daily update is claimed once per day."""
from datetime import datetime
import mailer as M
import sync as SY

def minutes_since(stamp):
    try: return (M.now() - datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=M.HOME)).total_seconds() / 60
    except Exception: return 1e9

def main():
    import os
    job = os.environ.get("INPUT_JOB", "tick") or "tick"
    if not SY.sync(): M.log("tick: GitHub not reachable, doing nothing"); return
    if job != "tick": M.log(f"manual job from the phone/GitHub: {job}")
    if job == "discover":
        try: n = M.discover(); M.research(max(20, n)); M.plan()
        except Exception as e: M.log(f"collect leads failed: {e}")
    elif job == "daily": M.daily()
    elif job == "deadlines": M.update_deadlines(200)
    elif job == "selftest":
        M.log(f"selftest: Claude keys available: {len(M.api_keys())}")
        try: M.smtp().quit(); M.log("selftest: Gmail login OK")
        except Exception as e: M.log(f"selftest: Gmail login FAILED: {e}")
        try: M.log("selftest: Claude says " + M.llm("Reply with one word: ready").strip()[:20])
        except Exception as e: M.log(f"selftest: Claude FAILED: {e}")
    elif job == "replies":
        try: M.check_replies()
        except Exception as e: M.log(f"reply check failed: {e}")
    M.heartbeat()
    M.recover_stale()
    t, st, c = M.now(), M.state(), M.cfg()
    if st.get("last_daily") != t.strftime("%Y-%m-%d") and t.strftime("%H:%M") >= c["daily_time"] and M.claim_daily():
        M.daily()
    sent = M.send_due(max_n=2, gap=(150, 300))   # gentle: at most 2 per run, 2.5-5 min apart
    if minutes_since(M.state().get("last_reply_check", "")) >= 170 and any(r["status"] in ("sent", "followup_sent") for r in M.load()):
        try: M.check_replies()
        except Exception as e: M.log(f"reply check failed: {e}")
    M.write_schedule()
    M.log(f"tick done: {sent} sent")
    SY.sync(f"github tick {t:%Y-%m-%d %H:%M}")

if __name__ == "__main__":
    main()
