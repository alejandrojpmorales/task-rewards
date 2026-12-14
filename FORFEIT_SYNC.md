# Forfeit sync

Forfeit has no public API, so task-rewards can't pull goals itself. Instead a
bridge reads your goals through the Overlord (Forfeit) connector in Claude and
pushes approved days to task-rewards.

## 1. Server setup

Set a long random secret in the deployment env vars (Vercel → Settings →
Environment Variables) and redeploy:

```
FORFEIT_SYNC_TOKEN=<random string>
```

Without it the endpoint answers `503 forfeit_sync_disabled`.

## 2. Endpoint

`POST /api/forfeit/sync` with header `Authorization: Bearer <FORFEIT_SYNC_TOKEN>`

```json
{"goals": [
  {"goal_id": "goal_9h0imdj1", "name": "Breakfast by 11:30am", "date": "2026-10-28", "status": "approved"}
]}
```

- `status: "approved"` earns points. `status: "failed"` (also `missed`,
  `rejected`, `expired`) takes points away (default `forfeit_missed` = 2.0).
  Every goal sent (any status) is listed under **Settings → Forfeit goals**,
  where you can set its own reward and penalty; blank uses the defaults.
- Penalties count from the day the feature was first turned on, never earlier.
  If a missed day is later approved (an appeal won), the penalty is refunded.
- Each goal is credited once per date, so re-sending is safe.
- Dates up to 7 days back are accepted. Today's goals count toward the daily
  total (mood multiplier applies); past days are credited directly with a
  transaction in History.

## 3. Bridge (Claude scheduled task)

Run this prompt on a schedule (e.g. hourly, or 00:30 + 12:00 daily) from a
Claude task that has the Overlord connector enabled:

> Use the Overlord connector. Call `list_goals`, then for each goal whose
> date range covers the last 2 days call `get_goal_actions` with
> `days_back=2`. Collect every (goal_id, name, date, status) for those days,
> including non-approved ones so new goals show up in Settings. POST them as
> `{"goals":[{"goal_id","name","date","status"}]}`
> to `https://<your-app>/api/forfeit/sync` with header
> `Authorization: Bearer <FORFEIT_SYNC_TOKEN>`. Report what was credited
> and skipped. Never submit evidence or change anything in Forfeit.

## Edge Config bridge (current setup)

A scheduled routine reads Forfeit and writes the results to the Edge Config store
`task-rewards-forfeit`, item `forfeit_goals`:

```json
{"updated_at": "2026-12-14T21:30:00Z",
 "goals": [{"goal_id": "...", "name": "...", "date": "YYYY-MM-DD", "status": "approved|failed|needsToSubmit"}]}
```

The app reads that item (env var `EDGE_CONFIG`, production only) when `/api/score`
runs, at most every 5 minutes, and only processes it when `updated_at` changes.
Each goal and day is credited or penalised once, so re-sending is safe.
