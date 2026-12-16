# Spec: the queue feeder stops polling subgen when it has nothing to feed (coaxk/subarr#698)

Date 2026-12-11. Base: `main` at `fbb98f6`. Size: small. Approved by Judd 2026-12-11 (option A).

## Why

subgen logs one access line per `GET /queue`. Over 24 h on the live pair, 22,722 of 27,542
subgen log lines (82%) were that request, which buries the lines that matter and shortens the
useful log window. The load itself is negligible.

## Measured (live, idle, 2026-12-11, 928 requests in 60 minutes)

| Source | Per hour | Idle behaviour today |
|---|---|---|
| queue feeder, 5 s | ~700 | always asks, even with an empty pending queue |
| subgen watchdog, 30 s | ~120 | needed: detects restarts and outages |
| dashboard cache, 30 s | ~110 | rebuilds whether or not anyone is looking |
| completion watcher, 30 s | 0 | returns before the request when the ledger has no open row |

The issue as first written blamed the completion watcher for the dashboard's share.

## Change

`PendingQueueFeeder.tick()` returns 0 before asking subgen for its queue when there is nothing
a queue reading could change: no PENDING row, no SUBMITTED row, and no in-flight reservation.
`PendingQueueStore.has_active()` answers the first two. The 5 s loop, `kick()`, task-health
reporting and everything after the request are unchanged.

## Approaches

- **A, chosen:** skip the request when idle. No latency change, since the loop still looks at
  its own store every 5 s. Leaves about 230/h (watchdog and dashboard).
- **B:** A, plus the dashboard reuses the watchdog's reading (about 120/h). Idle dashboard
  counts could be about a minute old, and it adds a shared cache.
- **C:** hide `/queue` from subgen's access log. Needs a subgen release and removes the
  evidence this diagnosis used.
- **Rejected, the issue's first idea:** back off from 5 s to 60 s and rely on `kick()`. Only
  manual scans, requeues and regenerate call `kick()`; coverage queueing, the scheduler and
  backfill do not, so their jobs could start up to 60 s late.

## Non-goals

Dashboard and watchdog cadence, UI polling, subgen's access log.

## Done when

Over an idle hour in production with no UI open, subgen logs under 250 `GET /queue`, and a job
enqueued without `kick()` is still submitted on the next 5 s tick.

## Rollout

Merge after the subarr-subgen `2026.12.4-r1` soak (not before 2026-12-16): production runs
`main` of this repo.
