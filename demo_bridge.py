import sqlite3, time
from app.brain.store import open_database
from app.brain import ledger

DB = "data/brain.db"

def attach_evidence_to_mission(db_path: str, job_id: int = 1, evidence_id: int = 1):
    con = sqlite3.connect(db_path)
    try:
        # Check what mission/evidence columns exist before editing anything
        missions = con.execute("SELECT * FROM missions WHERE job_id = ?", (job_id,)).fetchall()
        ev = con.execute("SELECT * FROM evidence WHERE evidence_id = ?", (evidence_id,)).fetchone()
        print("missions:", missions)
        print("evidence:", ev)
    finally:
        con.close()

def poll_ledger_and_confirm_test(job_id: int = 1, stretch_id: int = 1, evidence_id: int = 1):
    h = open_database(DB, busy_timeout_ms=5000)
    try:
        s = ledger.change_state(
            h,
            job_id=job_id,
            stretch_id=stretch_id,
            to_state="confirmed",
            reason="live bridge test",
            now_utc="2026-12-18T07:10:00.000Z",
            mission_id=None,
            evidence_id=evidence_id,
        )
        print("Confirmed:", stretch_id, s.state)
    except Exception as exc:
        print("Still blocked by ledger rule:", type(exc).__name__, exc)
    finally:
        h.close()

if __name__ == "__main__":
    attach_evidence_to_mission(DB, job_id=1, evidence_id=1)
    poll_ledger_and_confirm_test()
