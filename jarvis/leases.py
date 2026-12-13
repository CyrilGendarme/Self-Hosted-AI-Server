"""The hub's side of job leases: jobs whose server vanished mid-run are dispatched again.

A worker renews its job's lease every heartbeat (jarvis/worker.py). A running job without one for
lease_timeout_s lost its server (asleep, cut off, crashed): it goes back to its queue with a new
token, so another server of the fleet runs it and the former worker, if it wakes up, writes
nothing. After max_attempts dispatches it fails instead (a job that kills its servers).
"""

import logging
import threading
import uuid
from datetime import timedelta

from sqlalchemy import select, update

from jarvis.config import get_settings
from jarvis.db import Job, JobStatus, get_sessionmaker, utcnow

log = logging.getLogger("jarvis.leases")
LOCK_KEY = "jarvis:fleet:sweeper"


def recover_lost_jobs() -> list[str]:
    """Dispatch again (or fail) the running jobs whose lease expired. Returns their ids."""
    from jarvis.worker import enqueue

    s = get_settings()
    cutoff = utcnow() - timedelta(seconds=s.lease_timeout_s)
    recovered = []
    with get_sessionmaker()() as db:
        lost = db.scalars(select(Job).where(
            Job.status == JobStatus.running, Job.lease_token.is_not(None), Job.heartbeat_at < cutoff)).all()
        for job in lost:
            attempts, old_token, where = job.attempts or 1, job.lease_token, job.node or "its server"
            # Conditional on the token seen: a worker coming back meanwhile keeps its job
            guard = (Job.id == job.id, Job.lease_token == old_token, Job.status == JobStatus.running)
            if attempts >= s.max_attempts:
                done = db.execute(update(Job).where(*guard).values(
                    status=JobStatus.failed, finished_at=utcnow(),
                    error=f"Lost {where} mid-run ({attempts} attempt(s)): not run again"))
                db.commit()
                if done.rowcount:
                    log.warning("Job %s failed: lost %s, %d attempt(s)", job.id, where, attempts)
                    recovered.append(job.id)
                continue
            token = str(uuid.uuid4())
            done = db.execute(update(Job).where(*guard).values(
                status=JobStatus.queued, lease_token=token, attempts=attempts + 1, started_at=None,
                heartbeat_at=None, progress=None, result={"requeued": f"lost {where}"}))
            db.commit()
            if not done.rowcount:
                continue
            job = db.get(Job, job.id)
            db.refresh(job)
            try:
                job.celery_task_id = enqueue(job)
                db.commit()
                log.warning("Job %s dispatched again (lost %s, attempt %d)", job.id, where, attempts + 1)
            except Exception as e:  # Redis down: the next sweep sees it queued, not running
                log.error("Job %s: dispatch again failed: %s", job.id, e)
            recovered.append(job.id)
    return recovered


def _loop(stop: threading.Event, interval: float) -> None:
    from jarvis import fleet

    while not stop.wait(interval):
        try:
            # One sweeper even with several API processes
            if not fleet.redis_client().set(LOCK_KEY, "1", nx=True, ex=max(5, int(interval) - 2)):
                continue
            recover_lost_jobs()
            if get_settings().fleet:
                fleet.publish_hub()
        except Exception as e:
            log.warning("Lease sweep failed: %s", e)


def start_sweeper(interval: float = 30.0) -> threading.Event:
    """Background thread of the API process; set the returned event to stop it."""
    stop = threading.Event()
    threading.Thread(target=_loop, args=(stop, interval), daemon=True, name="lease-sweeper").start()
    return stop
