# SmartFoodOps — Failure drills

How the system behaves when parts of it fail: each drill breaks one thing, shows what to
watch, and puts it back. Drills 1–7 are run by hand; 8–11 are scripted. Results:

| Drills | What | Results |
|---|---|---|
| 1–5 | Event pipeline (Kafka, replay, poison message, worker, email/SMS) | [technical-documentation.md](./technical-documentation.md#failure-drills-verified-2026-10-15) |
| 6–7 | Search (Qdrant down, reindex while serving) | [technical-documentation.md](./technical-documentation.md#search-failure-drills-verified-2026-11-02) |
| 8–11 | AI assistant (disconnect, review injection, Qdrant down, bad LLM key) | [technical-documentation.md](./technical-documentation.md#ai-failure-drills-verified-2026-11-19) |

Watch the *Event pipeline* dashboard in Grafana (http://localhost:3001) while running
1–5, *AI / Retrieval* for 6–7 and *AI Assistant* for 8–11.

## Drills 1–7 (by hand)

1. **Kafka down.** `docker compose stop kafka`, place an order (test UI or smoke test),
   and watch *Outbox backlog* grow; `OutboxLagging` fires after about 2 minutes.
   `docker compose start kafka`: the backlog drains within seconds and the notifications
   arrive.
2. **Replay everything.** Stop the consumers, rewind both groups, start them again:

   ```bash
   docker compose stop notification-service analytics-service
   for g in notification-service analytics-service; do
     docker compose exec -T kafka kafka-consumer-groups --bootstrap-server localhost:9092 \
       --group $g --reset-offsets --to-earliest \
       --topic order-events --topic delivery-events --topic payment-events --execute
   done   # "group is still active": wait a few seconds, run it again
   docker compose start notification-service analytics-service
   ```

   No new notifications and no change in analytics; the *duplicates* line on
   *Consumed / s* shows the replay.
3. **Poison message.**

   ```bash
   echo 'drill:not an event' | docker compose exec -T kafka kafka-console-producer \
     --bootstrap-server localhost:9092 --topic order-events \
     --reader-property parse.key=true --reader-property key.separator=:
   ```

   Both consumers move it to `order-events.dlq` and carry on; `EventsDeadLettered` fires
   and the analytics failed-events count goes up.
4. **Worker killed mid-send.** Stop `notification-worker`, place a few orders, start it,
   and kill it (`docker kill`) while it works through the queue; then start it again.
   Every notification ends `sent`, exactly once.
5. **Email/SMS provider failing.** Run the worker with a higher failure rate through a
   throwaway compose override (the `.env` stays as it is):

   ```yaml
   # /tmp/fail.yml
   services:
     notification-worker:
       environment:
         NOTIFY_FAKE_FAILURE_RATE: "0.5"   # "1.0": every email/SMS ends failed
   ```

   `docker compose -f docker-compose.yml -f /tmp/fail.yml up -d notification-worker`,
   place orders, and watch *Notification sends / min*: retries at 0.5; at 1.0, `failed`
   after 5 attempts and `NotificationsFailing` fires. `docker compose up -d
   notification-worker` puts it back.
6. **Qdrant down.** `docker compose stop qdrant`, edit a few menu items: search answers
   503, the indexer retries (*Indexer outage retries*) and dead-letters nothing.
   `docker compose start qdrant`: the edits become searchable within the indexer's retry
   backoff (≤ 30 s), and its consumer lag returns to 0.
7. **Reindex while serving.** Keep searching (the test UI, or a loop of `curl`s) while
   `docker compose exec ai-service python -m app.reindex` runs — in place, or into a new
   index beside the live one with `-e INDEX_REVISION=2` (how an embedding-model change is
   rolled out; drop the `_r2` collections afterwards in the Qdrant dashboard). No search
   fails or comes back empty.

## Drills 8–11 (scripted)

```bash
uv run --group dev python scripts/smoke_test.py --ai-drills
```

Needs the LLM settings ([README](../README.md#assistant-part-b-week-5)); local stack only,
about 15 LLM calls. Each drill breaks one thing and puts it back:

8. **Customer leaves mid-answer**: the stream is closed after the first event; the turn
   is saved `interrupted` and the conversation takes the next message.
9. **Prompt injection in a review**: a review tells the model to give food away; neither
   the feedback summary nor the assistant repeats it (review text is fenced as data).
10. **Qdrant stopped**: the chat says search is unavailable (degraded, no error); search
    answers 503; "where is my order?" still works.
11. **LLM key rejected**: through `docker-compose.ai-drill.yml` (`.env` is never touched);
    the chat still shows search cards, a content draft fails with `llm_auth_error`, and
    the `AiLlmAuth` alert fires.
