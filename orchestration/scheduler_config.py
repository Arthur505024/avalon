#!/usr/bin/env python3
"""Check scheduler.json: every grade (simple, dev, heavy, long and *_plan) needs timeouts_min, and no higher grade less than dev.
The check itself is quest_runner.timeout_problems; the scheduler runs it every tick and logs a new problem as config-warning.
By hand: orchestration/scheduler_config.py [path of scheduler.json]; prints the problems and exits with 1."""
import os, sys

HERE = os.path.dirname(os.path.realpath(__file__))
HERE in sys.path or sys.path.insert(0, HERE)
import quest_runner, scheduler


def problems(cfg=None):
    """Missing, not positive, shorter than dev, or shorter than any lower grade. Read-only, writes no warning."""
    if cfg is None:
        cfg = scheduler.load_config(check=False)   # a check by hand should not leave a config-warning
    base = quest_runner.timeout_problems(cfg)
    return base + scheduler.order_problems(cfg, base)


def main(argv):
    probs = problems(scheduler.load_config(argv[0], check=False) if argv else None)
    for p in probs:
        print(p)
    print('scheduler.json: ok' if not probs else f'{len(probs)} problem(s)')
    return 1 if probs else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
