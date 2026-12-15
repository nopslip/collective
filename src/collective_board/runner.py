"""Foreground runner. The fake backend is deterministic and offline."""

from __future__ import annotations

import signal
import time

from .service import Service

FAKE_RESULT = {
    "summary": "Deterministic fake research result.",
    "findings": [],
    "uncertainties": ["Fake backend does not access the web."],
    "suggested_next_step": "Review the request lifecycle result.",
}


def run_fake(
    service: Service, *, profile_name: str = "fake", slots: int = 1, once: bool = False
) -> dict:
    started = service.start_runner(
        backend="fake",
        profile_name=profile_name,
        profile={"capability": "research_web", "domains": []},
        model=None,
        slots=slots,
        job_cents=0,
        authorized_cents=0,
    )
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGINT, stop)
    try:
        while not stopping:
            service.runner_tick(started["run_id"], fake_result=FAKE_RESULT)
            if once:
                break
            time.sleep(2)
    finally:
        signal.signal(signal.SIGINT, previous)
        service.stop_runner(started["run_id"], reason="Fake runner stopped cleanly.")
    return started
