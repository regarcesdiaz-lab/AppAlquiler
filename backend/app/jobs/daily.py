"""What runs once a day: the monthly rent charges, at 00:05 in the business zone.

Each run first books the next one, so a failure today never stops tomorrow. The booked job has a
fixed id per day: restarting the worker, which also runs it at once to catch up, adds nothing.
"""

import datetime as dt

from app.core.timezone import business_zone, utc_now
from app.jobs.queue import get_queue
from app.jobs.runner import RETRY, run_job

RUN_AT = dt.time(0, 5)


def next_run(now: dt.datetime) -> dt.datetime:
    zone = business_zone()
    local = now.astimezone(zone)
    today = dt.datetime.combine(local.date(), RUN_AT, tzinfo=zone)
    return today if local < today else today + dt.timedelta(days=1)


def run_daily() -> None:
    """RQ entry point."""
    at = next_run(utc_now())
    get_queue().enqueue_at(at, run_daily, job_id=f"daily-{at.date().isoformat()}", retry=RETRY)
    run_job("post_rent_charges")
