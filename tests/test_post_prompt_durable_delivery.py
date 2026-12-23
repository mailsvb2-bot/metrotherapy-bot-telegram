from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

from services.db import db, mark_delivery_once
from services.jobs import add_job, claim_due_jobs, enqueue_post_prompt, mark_done, reschedule
from services.mood import create_session, mark_audio_sent, set_pre, set_post


def _session(uid: int, *, source: str = "demo", sent: bool = True) -> int:
    sid = create_session(uid, kind="work", source=source, day="2099-12-24")
    set_pre(sid, 0)
    if sent:
        mark_audio_sent(sid)
    return sid


def test_legacy_marker_without_job_is_repaired_and_concurrent_clicks_keep_one_queue():
    uid = 920001
    sid = _session(uid)
    mark_delivery_once(uid, "work", "post_prompt_schedule", sid)  # historical lost-job bug
    gate = Barrier(2)
    due = "2099-12-24T10:00:00+00:00"
    def click(_):
        gate.wait(timeout=10)
        return enqueue_post_prompt(uid, sid, due)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(click, (1, 2))) == 1
    job, = claim_due_jobs(due)
    assert job.job_type == "post_prompt"
    assert not enqueue_post_prompt(uid, sid, due)
    retry = "2099-12-24T10:01:00+00:00"
    assert reschedule(job, retry, last_error="synthetic network timeout")
    assert not enqueue_post_prompt(uid, sid, retry)
    claimed, = claim_due_jobs(retry)
    assert claimed.id == job.id
    assert mark_done(claimed.id, claimed.lock_token, last_error="synthetic terminal failure")
    assert enqueue_post_prompt(uid, sid, retry)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND done_at IS NULL", (uid,)).fetchone()[0] == 1


def test_queued_existing_prompt_is_accelerated_without_deleting_it_and_final_marker_blocks_repeat():
    uid = 920002
    sid = _session(uid)
    later = "2099-12-24T11:00:00+00:00"
    earlier = "2099-12-24T10:00:00+00:00"
    assert add_job(uid, "post_prompt", later, {"session_id": str(sid),"run_at": int(datetime.fromisoformat(later).timestamp())})
    with db() as conn:
        original = conn.execute("SELECT id,job_key FROM jobs WHERE user_id=?", (uid,)).fetchone()
    assert not enqueue_post_prompt(uid, sid, earlier)
    claimed, = claim_due_jobs(earlier)
    assert claimed.id == original["id"] and claimed.job_key == original["job_key"]
    mark_delivery_once(uid, "work", "post_prompt_sent", sid)
    assert mark_done(claimed.id, claimed.lock_token)
    assert not enqueue_post_prompt(uid, sid, earlier)


def test_restricted_queue_never_claims_foreign_paid_unsent_or_rated_post_prompt():
    uid = 920003
    other = uid + 1
    valid = _session(uid)
    paid = _session(uid, source="auto")
    unsent = _session(uid, sent=False)
    rated = _session(uid)
    set_post(rated, 0)
    foreign = _session(other)
    due = "2099-12-24T10:00:00+00:00"
    for actor, sid in ((uid, paid), (uid, unsent), (uid, rated), (other, foreign), (uid, foreign)):
        assert add_job(actor, "post_prompt", due, {"session_id": str(sid)}, job_key=f"fixture:{actor}:{sid}")
    assert not enqueue_post_prompt(uid, unsent, due)
    assert not enqueue_post_prompt(uid, rated, due)
    assert not enqueue_post_prompt(uid, foreign, due)
    assert enqueue_post_prompt(uid, valid, due)
    result, = claim_due_jobs(due, demo_user_id=uid, demo_window=("2099-12-24T09:00:00+00:00", "2099-12-24T11:00:00+00:00"))
    assert result.user_id == uid and f'"session_id": "{valid}"' in result.payload
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE locked_at IS NOT NULL").fetchone()[0] == 1
