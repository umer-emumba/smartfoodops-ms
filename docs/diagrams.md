# SmartFoodOps — Diagrams

Mermaid diagrams, rendered natively by GitHub — kept as text so they can't silently drift
out of sync with the code the way an exported image would. See
[architecture.md](./architecture.md) for the prose description of everything here.

## Microservices architecture

```mermaid
graph TD
    Client[Client apps] --> GW1[api-gateway]
    Client -.->|"prod only: Kubernetes Service load-balances replicas"| GW2[api-gateway replica N]

    GW1 -->|REST| US[user-service]
    GW1 -->|REST| RS[restaurant-service]
    GW1 -->|REST| OS[order-service]
    GW1 -->|REST| DS[delivery-service]
    GW1 -->|REST| PS[payment-service]
    GW1 -->|REST| NS[notification-service]
    GW1 ==>|"SSE streaming proxy"| TS[tracking-service]
    GW1 -->|deny-list check + rate limit| Redis[(Redis)]
    US -->|deny-list write on block| Redis
    RS -->|"menu cache; restaurant owner key"| Redis

    OS -->|sync REST: quote at order creation| RS
    OS -->|"saga workflow + order-activities worker"| Temporal[(Temporal server)]
    RS -->|restaurant-activities worker| Temporal
    PS -->|payment-activities worker| Temporal
    DS -->|"delivery-activities worker"| Temporal

    OS -->|"state hash at creation (and rebuild)"| Redis
    DS -->|"GEO rider pool; PUBLISH location"| Redis
    TS -->|"order event → state + PUBLISH (one Lua script)"| Redis
    Redis -->|"Pub/Sub + state keys"| TS
    TS -.->|"fallback when a state key is missing"| OS
    TS -.->|fallback| RS

    US --> UserDB[(user_db)]
    RS --> RestDB[(restaurant_db)]
    OS --> OrderDB[(order_db)]
    DS --> DeliveryDB[(delivery_db)]
    DS --> Mongo[(MongoDB: rider_location_pings)]
    PS --> PaymentDB[(payment_db)]
    NS --> NotifDB[(notification_db)]

    GW1 -->|REST| AS[analytics-service]

    OrderDB -->|"outbox → order-worker (Celery beat relay)"| Kafka[(Kafka + Schema Registry: order/delivery/payment/restaurant-events)]
    RestDB -->|"outbox → restaurant-worker (catalog snapshots)"| Kafka
    DeliveryDB -->|"outbox → delivery-worker"| Kafka
    PaymentDB -->|"outbox → payment-worker"| Kafka
    Kafka -->|consumer group| NS
    Kafka -->|"consumer group (+ .dlq topics)"| AS
    Kafka -->|"consumer group (order-, delivery-events)"| TS
    AS --> AnalyticsDB[(MongoDB: analytics)]
    NS -->|"send tasks"| Rabbit[(RabbitMQ)]
    Rabbit --> NW[notification-worker]
    NW --> NotifDB

    GW1 -->|"REST: /v1/ai/search"| AI[ai-service]
    Kafka -->|"consumer group ai-indexer (restaurant-events, OrderDelivered)"| AI
    AI -->|"hybrid search + conditional upserts"| Qdrant[(Qdrant: search index)]
    AI --> AIDB[(ai_db)]
    AI -.->|"reindex only: /internal exports"| RS
    AI -.->|reindex only| OS
```

Solid arrows are built; dotted arrows are the
tracking-service fallbacks and ai-service's backfill (`python -m app.reindex`, run by
hand) (`/internal/*` calls made only when a Redis state key is
missing), or, for the `api-gateway` replica line, production-only (Kubernetes
`Deployment`/`HPA` + `Service` — never built locally, see
[technical-documentation.md](./technical-documentation.md#gateway-single-entry-point-not-a-spof)
for why). Each service's Temporal worker runs inside the service process in development
and as a separate process (`python -m app.worker`) in production. Order and
delivery updates reach live tracking through Kafka (tracking-service's consumer group), so
none is lost; Redis Pub/Sub then carries each one to the tracking replica that holds the
viewer's stream. Rider positions go to Redis directly. Every database is a separate Postgres container — database-per-service,
no shared instance. The relay workers (`order-worker`, `payment-worker`,
`delivery-worker`) also use RabbitMQ — for their beat schedule — not drawn. Every process
also sends traces to Jaeger and serves metrics to Prometheus; see
[Observability](#observability).

## How data moves through one order (REST, Temporal, Pub/Sub, SSE)

A plain-language walkthrough of one order, showing which mechanism carries each piece
of data. Each mechanism has one job:

| Mechanism | Its job | Kept if nobody is listening? |
|---|---|---|
| **REST** (through api-gateway) | A user *does* something: place an order, accept, pick up | — (request/response) |
| **Temporal task queues** | The saga hands *work* to the service that owns the data | ✅ durable, retried |
| **Temporal signals** | Tell the waiting saga that a user acted ("restaurant accepted") | ✅ durable |
| **Redis Pub/Sub** | Carry each change to the tracking-service replica holding the viewer's stream | ❌ — the latest state is saved next to it, sent as a snapshot on (re)connect |
| **SSE** (Server-Sent Events) | Push those changes to open screens (one-way, plain HTTP) | ❌ — the screen gets a fresh snapshot when it reconnects |
| **Outbox → Kafka** | Guaranteed order status updates for live screens, notifications (in-app, email, SMS, via Celery) and analytics | ✅ |

### Overview

Everything in an order travels one of two ways.

**A. Doing things** — a user acts, the saga does the work:

```mermaid
flowchart LR
    U["Customer / Restaurant / Rider"] -->|REST| GW[api-gateway]
    GW -->|REST| API["order-service<br/>delivery-service"]
    API -->|"start saga, signals"| T[("Temporal<br/>task queues")]
    T -->|"work (activities)"| W["restaurant-, payment-,<br/>delivery-, order-service<br/>workers"]
```

**B. Telling screens** — every change is announced and pushed to whoever is watching.
Order and delivery changes go through Kafka, so they can't be lost; rider positions go
to Redis directly (frequent, and fine to drop one):

```mermaid
flowchart LR
    OS[order-service] -->|"outbox → Kafka<br/>(order-events)"| TC["tracking-service<br/>consumer"]
    DS[delivery-service] -->|"outbox → Kafka<br/>(delivery-events)"| TC
    TC -->|"save latest state + PUBLISH"| RD[("Redis<br/>Pub/Sub")]
    DS -->|"PUBLISH location"| RD
    RD -->|SUBSCRIBE| TS["tracking-service<br/>(replica holding the stream)"]
    TS -->|SSE| GW[api-gateway]
    GW -->|SSE| S["Customer app<br/>Restaurant dashboard<br/>Rider app"]
```

Guaranteed notifications and analytics are a third path — see step 7.

### Step 1 — The customer places the order (REST)

The customer's request is answered straight away; the rest happens in the background.
Order-service checks prices with restaurant-service, saves the order as `created`
(with an `OrderPlaced` outbox row, in the same transaction), writes the order's live
state to Redis, starts the saga, and replies `201`.

```mermaid
sequenceDiagram
    actor C as Customer
    participant GW as api-gateway
    participant OS as order-service
    participant RS as restaurant-service
    participant T as Temporal

    C->>GW: POST /v1/orders (REST)
    GW->>OS: forward
    OS->>RS: quote: live prices, stock, owner (REST)
    OS->>OS: save order `created` + outbox row (one DB transaction)
    OS->>T: start saga order-{id}
    OS-->>C: 201 created
```

### Step 2 — The saga prepares the order (Temporal task queues)

The saga runs inside order-service's worker. It doesn't call other services' APIs: it
puts each job on the task queue of the service that owns the data, and that service's
worker does it in its own database. Temporal retries a job that fails for a temporary
reason.

```mermaid
sequenceDiagram
    participant S as Saga (order-saga queue)
    participant RS as restaurant-service worker
    participant OS as order-service worker
    participant PS as payment-service worker

    S->>RS: reserve_order (restaurant-activities queue)
    RS-->>S: stock + kitchen slot reserved
    S->>OS: apply_pricing (order-activities queue)
    S->>PS: authorize (payment-activities queue)
    PS-->>S: money held on the card
    S->>OS: transition_order → awaiting_restaurant_acceptance
```

### Step 3 — The restaurant is notified (Kafka → Redis Pub/Sub → SSE)

The status change is saved together with an `OrderAwaitingRestaurant` outbox row. The
relay sends it to Kafka within about a second, and tracking-service's consumer applies
it in one Redis script: it saves the latest state, adds the order to the restaurant's
"waiting" list, and **publishes** `new_order` on the restaurant's channel. The
tracking-service replica holding the open dashboard is subscribed to that channel and
pushes the message down its SSE stream. If Redis or the consumer is down, the event
waits in Kafka and is applied once they're back.

```mermaid
sequenceDiagram
    participant OS as order-service
    participant K as Kafka
    participant TC as tracking-service consumer
    participant RD as Redis
    participant TS as tracking-service (stream)
    participant GW as api-gateway
    actor R as Restaurant dashboard

    R->>GW: GET /v1/tracking/restaurants/{id} (SSE, opened earlier)
    GW->>TS: stream
    TS->>RD: SUBSCRIBE tracking:restaurant:{id}
    TS-->>R: snapshot: orders already waiting
    OS->>K: OrderAwaitingRestaurant (outbox → relay)
    K->>TC: poll
    TC->>RD: save state + pending + PUBLISH new_order (one Lua script)
    RD-->>TS: message
    TS-->>R: event: new_order (SSE, via the gateway)
```

If the dashboard was closed at that moment, nothing is lost: when it reconnects, the
snapshot lists every order still waiting. If nobody answers within 5 minutes, the saga
rejects the order and undoes steps 1–2.

### Step 4 — The restaurant accepts (REST → Temporal signal)

The accept button doesn't change the order itself. Order-service checks that this
admin owns the order and that it's still waiting, then **signals** the saga and replies
`202`. The saga, which was waiting for exactly this, continues.

```mermaid
sequenceDiagram
    actor R as Restaurant dashboard
    participant OS as order-service
    participant T as Temporal
    participant S as Saga
    participant K as Kafka
    actor C as Customer app

    R->>OS: POST /v1/orders/{id}/restaurant-response {accept} (REST)
    OS->>T: signal restaurant_response
    OS-->>R: 202
    T->>S: wakes the waiting saga
    S->>OS: transition_order → confirmed (order-activities queue)
    OS->>K: OrderConfirmed (outbox → relay)
    K-->>C: status: confirmed (tracking-service → Redis Pub/Sub → SSE)
```

### Step 5 — A rider is offered the order (Temporal task queue → Kafka → SSE)

The saga asks delivery-service to create the delivery and offer it to the nearest free
rider (found with Redis GEO, claimed with one atomic database update). The offer
expires in 60 seconds. Its `DeliveryStatusUpdated` event reaches tracking-service
through Kafka, which pushes `offer` on the rider's live feed; the app then reads the
offer over REST. (The app also checks every 30s, in case its feed is down.)

```mermaid
sequenceDiagram
    participant S as Saga
    participant DS as delivery-service
    participant K as Kafka
    participant TS as tracking-service
    actor D as Rider app

    D->>TS: GET /v1/tracking/riders/me (SSE, opened at login)
    S->>DS: create_delivery (delivery-activities queue)
    S->>DS: offer_to_nearest_rider
    DS-->>S: offered to rider X (expires in 60s)
    DS->>K: DeliveryStatusUpdated → offered (outbox → relay)
    K->>TS: consumer: rider state + PUBLISH (Redis)
    TS-->>D: event: offer
    D->>DS: GET /v1/riders/me/offer (REST)
    DS-->>D: the offer
```

### Step 6 — The rider accepts and delivers; the customer watches live (REST → signal → Pub/Sub → SSE)

Every rider action follows the same pattern: REST to delivery-service, which signals
the saga; the saga makes the change; the change is pushed to the customer (and the
rider's own feed). Order status, delivery status and ETAs arrive through Kafka as in
steps 3–5; location pings are published by delivery-service directly.

```mermaid
sequenceDiagram
    actor D as Rider app
    participant DS as delivery-service
    participant S as Saga
    participant PS as payment-service
    participant K as Kafka
    participant RD as Redis
    actor C as Customer app

    D->>DS: POST …/accept (REST)
    DS->>S: signal rider_response
    S->>DS: delivery → assigned, compute ETA
    DS->>K: DeliveryStatusUpdated, DeliveryEtaUpdated (outbox)
    K-->>C: SSE: assigned, ETA (tracking-service → Redis)
    K-->>D: SSE: delivery assigned (rider feed)
    D->>DS: PATCH /v1/riders/me/location (REST, repeated)
    DS->>RD: PUBLISH location
    RD-->>C: SSE: rider position
    D->>DS: POST …/picked-up, then …/delivered (REST)
    DS->>S: signals picked_up, delivered
    S->>PS: capture (payment-activities queue)
    S->>K: OrderDelivered (order-service's outbox)
    K-->>C: SSE: delivered (tracking-service → Redis) — the stream closes
```

### Step 7 — Guaranteed notifications and analytics (outbox → Kafka → Celery)

Messages that must arrive use the outbox: every change above writes an event row
(`OrderPlaced`, `OrderAwaitingRestaurant`, `RiderAssigned`, …) in the same database
transaction. A relay worker publishes it to Kafka within about a second; tracking-service
updates the live screens (order and delivery status, ETAs, rider offers), notification-service tells the customer,
restaurant and rider, and analytics-service updates its metrics. The full path, with
failure handling, is in [Event flow](#event-flow-outbox--kafka--consumers--celery).

### Summary

| # | Step | Mechanism |
|---|---|---|
| 1 | Customer places the order | REST |
| 2 | Saga reserves stock, prices, holds the money | Temporal task queues |
| 3 | Restaurant sees the new order | Outbox → Kafka → Redis Pub/Sub → SSE |
| 4 | Restaurant accepts | REST → Temporal signal |
| 5 | Rider gets the offer | Temporal task queue; outbox → Kafka → rider's SSE feed, then REST |
| 6 | Rider accepts, moves, delivers; customer watches | REST → signal; status via Kafka, location direct; Redis Pub/Sub → SSE |
| 7 | Live order status; notifications (in-app, email, SMS); analytics | Outbox → Kafka (→ Celery for sends) |

## Event flow (outbox → Kafka → consumers → Celery)

One event from the business write to the notification it causes. Each arrow says what
happens when that hop fails.

```mermaid
flowchart LR
    subgraph producer["order- / payment- / delivery-service"]
        W["business write<br/>+ outbox row<br/>(one transaction)"] --> OB[(outbox_events)]
    end
    OB -->|"relay worker, every 1s:<br/>advisory lock → read → produce → flush → dispatched_at<br/>(Kafka down: rows wait, retried each tick)"| K[("Kafka topic<br/>key = aggregate ID")]
    K -->|"poll → deserialize (Schema Registry)"| NC["notification-service consumer"]
    K --> AC["analytics-service consumer"]
    K -->|"order-, delivery-events"| TC["tracking-service consumer"]
    TC -->|"Lua: state + PUBLISH, never backwards;<br/>Redis down: wait and retry"| RDS[(Redis → live feeds)]
    NC -->|"notifications + processed_events<br/>(one transaction), then commit offset"| NDB[(notification_db)]
    NC -->|"after commit: one task per row"| MQ[(RabbitMQ)]
    MQ --> NW["notification-worker<br/>send; retry 2s, 4s, 8s, 16s;<br/>failed after 5"]
    NW --> NDB
    AC -->|"idempotent upserts,<br/>then commit offset"| M[(MongoDB analytics)]
    NC -.->|"handler failed 3×, or bad bytes"| DLQ[("topic.dlq")]
    AC -.-> DLQ
    TC -.-> DLQ
    DLQ -.->|raw| AC
```

```mermaid
sequenceDiagram
    autonumber
    participant API as order-service (saga activity)
    participant DB as order_db
    participant R as order-worker (relay)
    participant K as Kafka
    participant N as notification-service
    participant NDB as notification_db
    participant Q as RabbitMQ
    participant W as notification-worker

    API->>DB: UPDATE orders + INSERT outbox_events (one transaction)
    R->>DB: pg_try_advisory_xact_lock, SELECT undispatched ORDER BY created_at
    R->>K: produce (key = order ID, headers: event_type, traceparent)
    K-->>R: ack (acks=all)
    R->>DB: SET dispatched_at, COMMIT
    K->>N: poll
    N->>NDB: INSERT notifications (pending) + processed_events, COMMIT
    N->>K: commit offset
    N->>Q: send_notification(id), one per row
    Q->>W: deliver (acked only when the task finishes)
    W->>NDB: SELECT … FOR UPDATE SKIP LOCKED, send, status = sent
    Note over R,K: crash before COMMIT → re-published → N finds processed_events → no-op
    Note over N,Q: crash before enqueue → the 30s sweep re-enqueues pending rows
```

## Trace path (one order = one trace)

The W3C `traceparent` crosses every hop, so the whole order — including the work done
long after the request returned — is one trace in Jaeger.

```mermaid
flowchart LR
    C[client] -->|HTTP| GW[api-gateway]
    GW -->|"HTTP + traceparent"| OS[order-service]
    OS -->|"HTTP"| RS1[restaurant-service<br/>quote]
    OS -->|"Temporal<br/>TracingInterceptor"| SAGA[order saga]
    SAGA -->|activities| RS[restaurant-service]
    SAGA --> PS[payment-service]
    SAGA --> DS[delivery-service]
    SAGA --> OSA[order-service<br/>transition_order]
    OSA -->|"outbox row stores traceparent"| OW[order-worker<br/>publish span]
    PS -.-> PW[payment-worker]
    DS -.-> DW[delivery-worker]
    OW -->|"Kafka header traceparent"| NS[notification-service<br/>process span]
    OW --> AS[analytics-service<br/>process span]
    OW --> TSC[tracking-service<br/>process span]
    NS -->|"Celery task message"| NW[notification-worker]
```

## Observability

```mermaid
flowchart LR
    subgraph apps["every app container (APIs and workers)"]
        P["process"]
    end
    P -->|"OTLP/HTTP spans"| J[Jaeger<br/>:16686]
    P -->|"JSON logs on stdout"| D[(Docker log files)]
    D -->|"tails via Docker socket"| A[Grafana Alloy]
    A --> L[Loki]
    PR[Prometheus<br/>:9090] -->|"scrape :9100 every 15s<br/>(Temporal SDK :9101)"| P
    PR -->|scrape| T[Temporal server]
    PR -->|scrape :15692| MQ[RabbitMQ]
    PR -->|"rules.yml → alerts"| PR
    G[Grafana<br/>:3001] --> PR
    G --> L
    G --> J
    L -.->|"trace_id → trace"| J
    J -.->|"trace → its logs"| L
```

All UIs are bound to localhost. Nothing is pushed to Prometheus — every process serves
its metrics on an internal port, and Prometheus pulls them.

## Order states

The order state diagram, with every transition's trigger and side effects, is in
[technical-documentation.md](./technical-documentation.md#order-lifecycle) (the
assignment asks for it there).

## Order lifecycle (sequence)

The happy path, as built. Every arrow into "Saga" from an endpoint is a Temporal signal;
every arrow out of it is an activity on that service's own task queue.

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    actor A as Restaurant admin
    actor R as Rider
    participant GW as api-gateway
    participant TS as tracking-service
    participant OS as order-service
    participant W as Saga (order-saga queue)
    participant RS as restaurant-service
    participant PS as payment-service
    participant DS as delivery-service

    A->>GW: GET /v1/tracking/restaurants/{id} (SSE)
    GW->>TS: stream
    C->>GW: POST /v1/orders (Idempotency-Key)
    GW->>OS: forward
    OS->>RS: POST /internal/restaurants/{id}/quote
    OS->>OS: commit order `created` + OrderPlaced outbox
    OS->>W: start workflow order-{id}
    OS-->>C: 201 `created`
    C->>GW: GET /v1/tracking/orders/{id} (SSE)
    GW->>TS: stream (snapshot, then live)
    W->>RS: reserve_order (stock + capacity, atomic)
    W->>RS: redeem_promotion (if a code was given)
    W->>OS: apply_pricing (tax, delivery fee)
    W->>PS: authorize (simulated card)
    W->>OS: transition → awaiting_restaurant_acceptance
    OS-)TS: OrderAwaitingRestaurant via Kafka → Redis PUBLISH → customer `status`, restaurant `new_order`
    A->>GW: POST /v1/orders/{id}/restaurant-response {accept}
    GW->>OS: signal restaurant_response
    W->>OS: transition → confirmed
    W->>DS: create_delivery (ready_at = now + prep time)
    W->>DS: offer_to_nearest_rider (GEOSEARCH + atomic claim)
    DS-)TS: DeliveryStatusUpdated via Kafka → rider feed `offer`
    R->>GW: GET /v1/riders/me/offer (after the push), POST …/accept
    GW->>DS: forward → signal rider_response
    W->>DS: transition_delivery → assigned, compute_eta
    W->>OS: transition → assigned (RiderAssigned)
    R->>GW: PATCH /v1/riders/me/location (repeated)
    DS-)TS: Redis PUBLISH → customer `location`
    A->>GW: POST /v1/orders/{id}/food-ready
    GW->>OS: forward → signal food_ready
    W->>DS: mark_food_ready (ready_at = now, rider's ETAs recomputed)
    DS-)TS: DeliveryFoodReady via Kafka → customer and rider `food_ready`
    R->>GW: POST …/picked-up → signal
    W->>DS: transition_delivery → picked_up
    W->>OS: transition → picked_up
    W->>RS: complete_reservation (capacity freed)
    R->>GW: POST …/delivered → signal
    W->>DS: transition_delivery → delivered
    W->>PS: capture (final settlement)
    W->>OS: transition → delivered
    W->>DS: release_rider (rider available again)
    TS-->>C: `status: delivered`, stream ends
```

The restaurant can mark the food ready any time from `confirmed` to pickup, including
during the rider search. Deadlines while waiting for pickup and delivery:

```mermaid
stateDiagram-v2
    [*] --> WaitingForFood: rider assigned
    WaitingForFood --> WaitingForPickup: food_ready
    WaitingForFood --> Cancelled: kitchen timeout
    WaitingForFood --> RiderSearch: rider drops out
    WaitingForPickup --> RiderSearch: rider drops out or is late
    RiderSearch --> WaitingForFood: assigned, food not ready
    RiderSearch --> WaitingForPickup: assigned, food ready
    WaitingForPickup --> PickedUp: picked_up
    PickedUp --> Delivered: delivered
    Cancelled --> [*]
    Delivered --> [*]
```

| Deadline | When | What happens |
|---|---|---|
| Food overdue | 15 min after it was due | flagged `food_overdue`; the order carries on |
| Kitchen timeout | 1 h after it was due | order `cancelled` (`kitchen_timeout`), full compensation |
| Rider late | 15 min after the later of "ready" and the rider's pickup ETA | rider released (`late`, back in the pool), next rider searched |
| Delivery overdue | 2 h after pickup | flagged `delivery_overdue`; a system admin can `mark-delivered` |

"Due" is confirmation + the restaurant's prep time. Flags count `order_saga_overdue`
and raise the `OrdersOverdue` alert; they don't change the order.

## Rider assignment and reassignment

One offer at a time, nearest first. A rider who declines, lets the offer expire, or drops
out is never offered that order again.

```mermaid
sequenceDiagram
    autonumber
    participant W as Saga
    participant DS as delivery-service
    participant Redis
    actor R1 as Rider 1 (nearest)
    actor R2 as Rider 2

    W->>DS: offer_to_nearest_rider(exclude = [])
    DS->>Redis: GEOSEARCH riders:available, 5 km (8, 12 on later looks), nearest first
    DS->>DS: UPDATE riders SET status='busy' WHERE id=R1 AND status='available'
    DS-->>W: offer to R1 (expires in 60s)
    alt R1 declines, or 60s pass
        R1->>DS: POST …/decline → signal rider_response(accepted=false)
        W->>DS: release_rider(declined / expired) → R1 available, reassignment_count + 1
        W->>DS: offer_to_nearest_rider(exclude = [R1])
        DS-->>W: offer to R2
        R2->>DS: POST …/accept → signal
        W->>DS: transition_delivery → assigned
    else R1 accepts, then drops out before pickup
        R1->>DS: POST …/accept → signal
        W->>DS: transition_delivery → assigned
        R1->>DS: POST …/drop-out (or no location ping for 3 min → stale-rider detector)
        DS->>W: signal rider_dropped
        W->>DS: release_rider(dropped) → R1 offline, reassignment_count + 1
        W->>DS: offer_to_nearest_rider(exclude = [R1]) → R2 …
    else R1 accepts, but hasn't picked up ready food 15 min after the later of "ready" and their pickup ETA
        W->>DS: release_rider(late) → R1 available, reassignment_count + 1
        W->>DS: offer_to_nearest_rider(exclude = [R1]) → R2 …
    end
    Note over W,DS: Riders who turned it down are asked again after 2 min.<br/>Nobody free → look again every 30s, farther out (5 → 8 → 12 km).<br/>After 10 min: compensate → order `cancelled` (no_rider_available)
```

## Cancellation and compensation

A customer (or system admin) can cancel until pickup. The saga undoes, in reverse order,
only what it actually did; every compensation is idempotent and retried until it succeeds.

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer
    participant OS as order-service
    participant W as Saga
    participant DS as delivery-service
    participant PS as payment-service
    participant RS as restaurant-service

    C->>OS: POST /v1/orders/{id}/cancel
    OS->>OS: can_cancel(status)? else 409
    OS->>W: signal cancel(actor, reason)
    OS-->>C: 202
    opt a delivery was created
        W->>DS: cancel_delivery (frees the rider)
    end
    opt payment was authorized
        W->>PS: void
    end
    opt a promotion was redeemed
        W->>RS: release_promotion
    end
    W->>RS: release_reservation (stock and capacity back)
    W->>OS: transition → cancelled (status_reason = reason or cancelled_by_customer)
```

The same compensation runs on every failure before pickup: restaurant rejects or doesn't
answer in 5 min (`rejected`), out of stock / at capacity / card declined (`rejected`), no
rider (`cancelled`), food not ready 1 h after it was due (`cancelled`, `kitchen_timeout`).
After pickup nothing is undone — the remaining steps retry until they succeed, and a
problem becomes a refund.

## Post-delivery refund

```mermaid
sequenceDiagram
    autonumber
    actor Admin as System admin
    participant OS as order-service
    participant RW as OrderRefundWorkflow (refund-{order_id})
    participant PS as payment-service

    Admin->>OS: POST /v1/orders/{id}/refund {amount?, reason}
    OS->>OS: delivered? not refunded yet? amount ≤ paid? else 409 / 422
    OS->>RW: start
    OS-->>Admin: 202
    RW->>PS: refund(refund_id = workflow ID) → payments.refunded_amount, RefundProcessed outbox
    RW->>OS: record_refund → orders.refunded_amount, history row
```

## Search and retrieval (Part B, Week 4)

The search index is a read model of restaurant-service and order-service, kept current
by their events. Decisions B4-D1…D21: [week4-plan.md](./week4-plan.md); reasoning and
measured results: [technical-documentation.md](./technical-documentation.md#search-retrieval-layer).
The collections themselves: [Qdrant collections](#qdrant-collections-ai-service-search-index).

### Components

```mermaid
flowchart LR
    subgraph sources["Sources of truth"]
        RS["restaurant-service<br/>catalog, reviews"] --> RDB[("restaurant_db<br/>+ outbox_events")]
        OS["order-service<br/>OrderDelivered + items"] --> ODB[("order_db<br/>+ outbox_events")]
    end
    RDB -->|"restaurant-worker relay, 1s"| RE[("restaurant-events")]
    ODB -->|"order-worker relay, 1s"| OE[("order-events")]

    subgraph ai["ai-service"]
        C["indexer consumer<br/>group ai-indexer"] --> D["documents.py<br/>template text + payload"]
        D --> E["embedding.py<br/>bge-base 768-d + BM25<br/>(one worker thread)"]
        E --> ST["store.py<br/>version check, payload-only or<br/>conditional upsert"]
        RX["app.reindex<br/>(backfill, by hand)"] --> D
        API["api/routes.py<br/>/v1/ai/search<br/>/v1/ai/search/history"] --> RT["retrieval.py<br/>filters + hybrid query + RRF"]
        RT --> E
    end
    RE --> C
    OE -->|"OrderDelivered only"| C
    ST --> Q[("Qdrant<br/>menu_items, restaurants,<br/>reviews, order_history")]
    RT --> Q
    RX -.->|"GET /internal/catalog/export"| RS
    RX -.->|"GET /internal/orders/delivered"| OS
    GW["api-gateway"] -->|"public, history needs a customer JWT"| API
    C -.->|"poison event after 3 tries"| DLQ[("topic.dlq")]
```

The same `Indexer` serves live events and the backfill, so both build identical
documents. A Qdrant outage is a `ConnectionError`: the consumer rewinds and waits, never
the DLQ. Embedding runs off the event loop in one thread, shared with query embedding.

### Indexing one change (event → vectors)

```mermaid
sequenceDiagram
    autonumber
    participant Owner as Restaurant owner
    participant RS as restaurant-service
    participant DB as restaurant_db
    participant RW as restaurant-worker (relay)
    participant K as Kafka restaurant-events
    participant IX as ai-service indexer
    participant EM as embedder (bge-base + BM25)
    participant Q as Qdrant

    Owner->>RS: PATCH /v1/restaurants/{id}/menu/items/{item}
    RS->>DB: UPDATE menu_items + catalog_version += 1 (row lock → version v)<br/>+ INSERT outbox MenuItemUpserted(full snapshot, source_version v)<br/>one transaction
    RW->>DB: every 1s: undispatched rows
    RW->>K: produce (key = restaurant ID, schema-validated)
    K->>IX: poll
    IX->>IX: documents.menu_item → text + payload
    IX->>Q: retrieve stored source_version + text
    alt stored version ≥ v (redelivery or older event)
        IX->>IX: skip — nothing embedded (result "stale")
    else text unchanged (stock, availability)
        IX->>Q: overwrite payload where version < v AND text = same<br/>(vectors kept, result "payload_only")
        Note over IX,Q: guard missed (text changed meanwhile) → falls through to embed
    else new or text changed
        IX->>EM: embed text (dense + sparse)
        EM-->>IX: vectors
        IX->>Q: upsert where source_version < v (result "written")
    end
    IX->>K: commit offset
    Note over Owner,Q: edit → searchable in ~0.4–1.7 s, IndexLagging alert above 30 s
```

Other events take shorter paths: `RestaurantStatusChanged` and a review's new rating set
fields on every older point of the restaurant (no embedding); `MenuItemDeleted` writes a
tombstone (no vectors, `deleted: true`) so a late older upsert can't bring the item back;
a rename of a restaurant or category re-sends its items.

### Indexing a delivered order (order history)

```mermaid
sequenceDiagram
    autonumber
    participant SG as order saga
    participant ODB as order_db
    participant OW as order-worker (relay)
    participant K as Kafka order-events
    participant IX as ai-service indexer
    participant Q as Qdrant order_history

    SG->>ODB: status delivered + outbox OrderDelivered (with items)
    OW->>K: produce
    K->>IX: poll (other order events ignored)
    IX->>Q: restaurant's point (name, cuisine)
    alt restaurant not indexed
        IX->>IX: skip (ai_orders_skipped_total)
    else
        IX->>Q: insert order point if absent (insert-only, never changes)
        IX->>Q: latest 50 orders of the customer (order_by delivered_at) + total count
        IX->>Q: upsert customer_summary point (favourite cuisines, dishes, places, spend)
    end
```

### Search (query → hits)

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant GW as api-gateway
    participant API as ai-service /v1/ai/search
    participant EM as embedder
    participant Q as Qdrant

    C->>GW: GET /v1/ai/search?q=something spicy&kind=item&max_price=800&lat&lng
    GW->>API: forward (rate limit 120/min per IP)
    API->>API: validate (lat+lng together, price/dietary only for item and cuisine)
    API->>EM: query vectors — dense with bge's search prefix, BM25 query form
    EM-->>API: dense (768) + sparse
    API->>API: filter = active restaurant, not deleted,<br/>available + in stock, price ≤, all dietary tags, within radius
    alt kind = item / restaurant / review
        API->>Q: query_points: prefetch dense (filter, 4×limit) + prefetch bm25 (filter, 4×limit)<br/>→ weighted RRF (dense 1.2, sparse 1.0)
    else kind = cuisine
        API->>Q: query_points_groups on menu_items, group_by cuisine, 3 dishes each
    end
    Q-->>API: ranked points + payloads
    API-->>C: {query, kind, hits: [{kind, id, score, text, data}]}
    Note over C,API: /v1/ai/search/history: customer JWT, filter customer_id = caller,<br/>doc_type = order — never anyone else's orders
    Note over API,Q: Qdrant down → 503 "Search is unavailable" (5 s timeout)
```

`score` is a fused rank, only meaningful for ordering. Week 5's assistant calls the
same `retrieve(query, filters)` directly instead of the HTTP API.

### Reindex and model change (blue/green collections)

```mermaid
flowchart TB
    EV["live events"] --> LIVE["running ai-service<br/>(current settings)"]
    LIVE --> Q1[("live index<br/>*__bge_base_en_v1_5_r1")]
    LIVE -->|searches| Q1

    CFG["1. new DENSE_MODEL or INDEX_REVISION + 1"] --> RX["2. python -m app.reindex<br/>with the new settings"]
    RX -->|"paged /internal exports,<br/>REPEATABLE READ snapshot per page,<br/>same Indexer"| Q2[("new index<br/>*__new_model_r1<br/>built beside the live one")]
    Q2 --> SW["3. restart ai-service on the new settings:<br/>searches and live events move to the new index"]
    SW --> RX2["4. reindex again: embeds only what changed<br/>between step 2 and step 3"]
    RX2 --> DEL["5. delete the old collections"]
    DEL -.-> Q1
```

Collection names carry the model and document revision, so two formats never mix in
one collection. A backfill during live traffic is safe — catalog writes only land if
newer, orders are insert-only — and re-running it on a current index embeds nothing,
which is what makes step 4 cheap. `scripts/compare_models.sh` uses the same mechanism
(revision 900) to score candidate models without touching the live index.

## AI assistant (Part B, Week 5)

ai-service runs a fixed LangGraph pipeline per chat turn; the LLM chooses and words,
code checks. Decisions B5-D1…D49: [week5-plan.md](./week5-plan.md); reasoning and
measurements: [technical-documentation.md](./technical-documentation.md#ai-assistant).
Its database: [`ai_db`](#ai_db-ai-service).

In this section: components · the assistant graph · one chat turn · memory across turns ·
restaurant suggestions · order explanation · restaurant content (sequence + draft states) ·
AI analytics · AI observability.

### Components

```mermaid
flowchart LR
    C["customer / restaurant / admin<br/>(React demo UI)"] --> GW["api-gateway<br/>AI streams: own pool + 20/min bucket"]
    GW -->|"POST /v1/ai/chat (SSE)<br/>GET /v1/ai/orders/{id}/explain (SSE)"| API["ai-service<br/>api/chat.py"]
    GW -->|"/v1/ai/content (202 + poll)"| CAPI["ai-service<br/>api/content.py"]
    GW -->|"GET /v1/analytics/ai"| AN["analytics-service"]

    subgraph ai["ai-service"]
        API --> G["assistant/graph.py<br/>understand → retrieve → pick → check → explain"]
        G --> LLM["llm.py<br/>models by role (smart / fast),<br/>provider by config, usage + cost"]
        G --> RT["retrieval.py (Week 4)"]
        G --> CH["check.py<br/>IDs, live price + stock,<br/>kitchen load, budget, spice"]
        API --> OE["order_explain.py<br/>order_facts.py (rules) +<br/>order_words.py (number guard)"]
    end
    LLM --> P["Anthropic / OpenAI-compatible API"]
    RT --> Q[("Qdrant")]
    CH -->|"quote, load"| RS["restaurant-service"]
    OE -->|"caller's own token"| OS["order- / delivery- /<br/>payment-service"]
    API --> ADB[("ai_db<br/>conversations, turns,<br/>interactions, drafts, outbox")]
    CAPI --> ADB
    CAPI -->|"Celery task"| MQ[("RabbitMQ")]
    MQ --> W["ai-worker<br/>content generation +<br/>outbox relay"]
    W --> ADB
    W --> LLM
    W -->|"ai-events"| K[("Kafka")]
    K --> AN
```

### The assistant graph (LangGraph)

`app/assistant/graph.py::build()`. Nodes are async functions; the arrows out of
`understand`, `retrieve` and `check` are conditional edges (`route`, `after_retrieve`,
`after_check`). The only loop is `check → pick`, at most once. No checkpointer, tools or
agent loop: the state (`TurnState`) lives for one turn (see *Memory across turns*).

```mermaid
flowchart TD
    S([START]) --> U["understand<br/>fast LLM: intent, filters, English query"]
    U -->|"greeting / out of scope"| RP["reply<br/>fixed text, no LLM"]
    U -->|"order_help"| OH["order_help<br/>latest order → rules → fast LLM words<br/>→ number guard"]
    U -->|"recommend_dishes / suggest_restaurants /<br/>order_history"| RT["retrieve<br/>Qdrant (filters inside the query)<br/>+ order profile, in parallel"]
    RT -->|"Qdrant down"| SD["search_down<br/>'search is unavailable' · degraded"]
    RT -->|"no candidates"| NO["nothing<br/>'nothing fits (…)', no LLM · refused"]
    RT -->|"candidates"| PK["pick<br/>smart LLM, short codes D1… / R1…"]
    PK --> CK["check (code)<br/>real IDs, live price + stock,<br/>kitchen load, budget, one restaurant"]
    CK -->|"problems on the 1st attempt<br/>(told what was wrong)"| PK
    CK -->|"passed · no match · or 2nd failure<br/>→ code-built fallback (degraded)"| EX["explain<br/>cards first, then fast LLM<br/>streams 2–3 sentences"]
    RP --> E([END])
    OH --> E
    SD --> E
    NO --> E
    EX --> E
```

| Node | Stream events it sends | LLM call |
|---|---|---|
| understand | `status: understanding` | fast (structured) |
| reply | `token` | — |
| order_help | `status: checking_order`, `facts`, `status: writing`, `token…` | fast |
| retrieve / search_down / nothing | `status: searching`; empty `cards` + `token` when nothing is shown | — |
| pick | `status: choosing` | smart (structured) |
| check | `status: checking` | — |
| explain | `cards` (with `interaction_id`), `status: writing`, `token…` | fast (streamed); none when degraded |

### One chat turn

```mermaid
sequenceDiagram
    autonumber
    participant C as Customer (browser)
    participant GW as api-gateway
    participant AI as ai-service
    participant DB as ai_db
    participant F as fast LLM
    participant S as smart LLM
    participant Q as Qdrant
    participant RS as restaurant-service
    participant O as order- / delivery- / payment-service

    C->>GW: POST /v1/ai/chat {message, conversation_id?, restaurant_id?, lat, lng}
    GW->>AI: stream proxy (customer JWT, ai bucket)
    AI->>DB: claim the conversation (busy_until), load last 6 turns + summary
    Note over AI,DB: already answering → 409 before any byte
    AI-->>C: event: status understanding
    AI->>F: understand: intent, filters (budget, spice, cuisine, exclude…), English query
    alt intent = recommend dishes / restaurants
        AI-->>C: event: status searching
        par
            AI->>Q: dishes (filters inside the query) — or restaurant suggestions
        and
            AI->>Q: the customer's order history (profile)
        end
        AI-->>C: event: status choosing
        AI->>S: pick from candidates shown as [D1]…[Dn] / [R1]…
        AI->>AI: map codes → IDs
        AI-->>C: event: status checking
        AI->>RS: quote (live price, availability, stock) + kitchen load, together
        AI->>AI: check: made-up IDs, budget, spice, busy kitchen, one restaurant per meal
        opt problems
            AI->>S: pick again once, told the problems
            Note over AI: still failing → code builds the answer from checked candidates (degraded)
        end
        AI-->>C: event: cards {dishes, restaurants, notes, interaction_id}
        AI-->>C: event: status writing
        AI->>F: explain, from the checked cards only
        F-->>C: event: token … (streamed)
    else order help ("where is my order?")
        AI-->>C: event: status checking_order
        AI->>O: the customer's latest order (GET /v1/orders?limit=1), then its order,<br/>delivery and payment records — all with the customer's own token
        AI->>AI: rules decide the situation → fast LLM words it → number guard (see Order explanation)
        AI-->>C: event: facts, then token …
        Note over C,AI: the chat always explains the LATEST order. Any other order:<br/>"Why is my order late?" on that order's page (GET /v1/ai/orders/{id}/explain)
    else greeting / out of scope
        AI-->>C: fixed reply (no LLM)
    end
    AI->>DB: save turn + interaction + AiInteractionRecorded (one transaction), free the conversation
    AI-->>C: event: done {conversation_id, interaction_id, status}
    Note over C,AI: client disconnects → the turn is cancelled (and the LLM call), saved as interrupted<br/>LLM down → search cards only (degraded) · Qdrant down → "search is unavailable" · never a 500<br/>past 45 s → running step cancelled, what was shown stays, saved degraded (turn_timeout)
```

### Memory across turns (a reply in the same chat)

The conversation's memory is in `ai_db`, not in LangGraph: each message builds a fresh
`TurnState` from the database and drops it when the turn ends. Only `understand` sees
the history; it turns a follow-up into a complete request, and the rest of the graph runs
as if it were the first message.

```mermaid
sequenceDiagram
    autonumber
    participant C as Customer
    participant AI as ai-service
    participant DB as ai_db
    participant F as fast LLM
    participant G as retrieve → pick → check → explain

    Note over C,AI: earlier: "dinner for 2 under Rs 2000, no beef" → Chicken Karahi Rs 1,200 + 2 × Naan
    C->>AI: POST /v1/ai/chat {message: "something cheaper", conversation_id}
    AI->>DB: claim busy_until (409 while answering · 404 if not theirs)
    AI->>DB: load summary + last 6 rows (3 Q&A, seq > summarized_seq)<br/>+ the last answer's meta (query, filters, dishes shown)
    AI->>F: understand: <conversation> history + summary + meta </conversation> + the message
    F-->>AI: refers_to_previous: true · subject "dinner" kept · 2 people, no beef kept<br/>· max_price_each below the cheapest shown
    AI->>G: run with the understanding only (no history)
    G-->>C: cards, token …
    AI->>DB: save the user row + assistant row (redacted) + meta, busy_until = null
    AI-->>C: done
    opt after the stream closes: more than 12 rows not yet summarized
        AI->>F: fold all but the newest 6 rows into the summary (≤ 2,000 chars, redacted)
        AI->>DB: summary, summarized_seq
    end
    Note over AI,DB: never stored: the short codes [D1]…, the customer's token, candidate lists
```

A new intent in a follow-up ("where is my order?" after food) simply routes elsewhere; a
repeated order question reads live data again. *New conversation* in the UI sends no
`conversation_id`: no history.

### Restaurant suggestions

`retrieval.py::suggest_restaurants`, for `GET /v1/ai/restaurants/suggest` and the chat's
`suggest_restaurants` intent (B5-D16). Kitchen load is read live, never indexed.

```mermaid
flowchart LR
    Q["query + filters<br/>(price, diet, spice, exclude,<br/>cuisine, rating, area)"] --> D["Qdrant: matching dishes,<br/>grouped by restaurant<br/>(best 3 each, 2× the asked number)"]
    D --> L["restaurant-service<br/>POST /internal/restaurants/load<br/>(1 s timeout)"]
    L --> F{"full or not<br/>taking orders?"}
    F -->|yes| X["left out"]
    F -->|"no / unknown"| S["score = match × rating × load"]
    S --> R["ranked restaurant cards<br/>(name, cuisine, rating, busy,<br/>matching dishes)"]
```

| Factor | Range | How |
|---|---|---|
| match | 0–1 | best dish's score ÷ the best restaurant's |
| rating | 0.6–1.0 | Bayesian average (prior 3.5 ★ weighted as 5 reviews), so 1 review of 5 ★ doesn't beat 200 of 4.5 ★ |
| load | 0.5–1.0 | 1 − 0.5 × kitchen utilization; lookup failed → 1.0 (treated as idle), card shows `load: null` |

### Order explanation

```mermaid
sequenceDiagram
    autonumber
    participant C as Customer
    participant AI as ai-service
    participant O as order- / delivery- / payment-service
    participant RS as restaurant-service
    participant F as fast LLM

    C->>AI: GET /v1/ai/orders/{id}/explain (via the gateway)
    AI->>O: GET the order, delivery and payment as the caller (their token)
    Note over AI,O: not theirs → 403 / 404, the same as GET /v1/orders/{id}
    AI->>RS: kitchen load (only for open orders)
    AI->>AI: order_facts: one of 14 situations by rules<br/>(kitchen late, rider late, rejected, refunded…) + true sentences with the numbers
    AI-->>C: event: facts {situation, facts}
    AI->>F: word the facts in 2–3 sentences (notes people typed are fenced)
    AI->>AI: number guard: every number must be in the facts,<br/>else the code-written text is used
    AI-->>C: event: token … then done {interaction_id, situation}
```

### Restaurant content (background)

```mermaid
sequenceDiagram
    autonumber
    participant R as Restaurant owner
    participant AI as ai-service
    participant MQ as RabbitMQ
    participant W as ai-worker
    participant Q as Qdrant
    participant L as LLM
    participant RS as restaurant-service

    R->>AI: POST /v1/ai/content {restaurant_id, kind, …} (AI tab → "Generate")
    AI->>RS: owner check (not the owner → 403)
    AI->>AI: draft pending (ai_db)
    AI-->>R: 202 draft {status: pending}
    AI->>MQ: generate(draft_id)
    MQ->>W: task
    W->>W: claim pending → generating (row lock, attempts + 1,<br/>already at 3 → failed, too_many_attempts)
    W->>Q: facts: the restaurant's menu, reviews, dish order counts
    W->>L: write (reviews and notes fenced) · feedback: batches of 25, then combine
    W->>W: per-kind checks in code (one retry with the problems)
    W->>W: ready / failed + AiInteractionRecorded (outbox)<br/>rate limit or outage → pending again, task retried with backoff
    loop every 2 s while pending / generating
        R->>AI: GET /v1/ai/content?restaurant_id=
    end
    R->>AI: POST /v1/ai/content/{id}/accept
    AI->>AI: ready → applying (one winner: a 2nd accept or a reject now gets 409)
    AI->>RS: PATCH the menu item / POST the promotion (dates from today), with the owner's token
    Note over AI,RS: promo code already exists with the same offer → counted as applied (a retry)<br/>restaurant-service refuses or is down → back to ready, the owner can try again
    AI->>AI: applying → accepted + ContentDraftDecided (outbox)
```

Owners generate content only from the **AI content** tab (dish descriptions for dishes that
already exist: the facts are read from the index). The Menu and Promotions tabs have no AI
button.

#### Draft states (`content_drafts.status`)

```mermaid
stateDiagram-v2
    [*] --> pending: POST /v1/ai/content (202)
    pending --> generating: worker claims it (attempts + 1)
    pending --> failed: claimed with 3 attempts used (too_many_attempts)
    generating --> ready: generated and passed its checks
    generating --> pending: rate limit / outage (retried with backoff)
    generating --> failed: bad output twice, bad key, unknown dish…
    generating --> generating: lease (30 min) expired → the sweep re-queues it
    ready --> applying: owner accepts
    ready --> rejected: owner rejects
    applying --> accepted: applied through restaurant-service (or nothing to apply)
    applying --> ready: apply failed (try again)
    applying --> applying: stuck > 60 s → a new accept takes over
    accepted --> [*]
    rejected --> [*]
    failed --> [*]
```

The sweep (`sweep_content`, every 60 s on ai-worker) re-queues drafts still `pending`
after 2 minutes and `generating` drafts whose worker's lease ran out. A dish pick, message
or feedback summary has nothing to apply: accepting records the decision only.

### AI analytics

```mermaid
flowchart LR
    T["chat turn / explanation /<br/>content generation"] -->|"same transaction"| OB[("ai_db outbox_events")]
    D["draft accepted / rejected"] -->|"same transaction"| OB
    OB -->|"ai-worker relay"| K[("ai-events")]
    ORD["order placed from a card<br/>(ai_interaction_id)"] --> OE[("order-events")]
    K --> AN["analytics-service"]
    OE --> AN
    AN --> M[("Mongo: ai_interactions,<br/>ai_content_decisions, order_facts")]
    M --> API["GET /v1/analytics/ai (admin)<br/>usage · answered · conversion ·<br/>acceptance · response time · engagement"]
```

### AI observability

The same stack as every other service (B5-D38); spans and metrics carry codes and counts,
never customer or model text (B5-D37).

```mermaid
flowchart LR
    subgraph ai["ai-service / ai-worker"]
        ST["spans: assistant.&lt;node&gt; per graph step<br/>llm &lt;role&gt; per LLM call (GenAI attributes)<br/>order_explain.word · content.generate"]
        MT["metrics: ai_assistant_first_output_seconds ·<br/>ai_assistant_answer_seconds · ai_assistant_turns_total ·<br/>ai_assistant_made_up_ids_total · ai_llm_calls_total ·<br/>ai_llm_call_seconds · ai_llm_tokens_total · ai_llm_cost_usd_total ·<br/>ai_order_explanations_total · ai_content_drafts_total"]
        DB[("ai_db ai_interactions<br/>tokens per step, cost, latency")]
    end
    ST -->|OTLP| J["Jaeger<br/>one trace: gateway → ai-service<br/>→ restaurant / order services"]
    MT -->|scrape| P["Prometheus"]
    P --> GF["Grafana<br/>'SmartFoodOps — AI Assistant' (17 panels)"]
    P --> AL["alerts:<br/>AiLlmErrors (> 20 % failing, 5 min)<br/>AiLlmAuth (key rejected, critical)<br/>AiAnswersSlow (first output p95 > 4 s, 10 min)"]
```

Failure drills (`smoke_test.py --ai-drills`): client disconnect, prompt injection in a
review, Qdrant down, bad LLM key (through `docker-compose.ai-drill.yml`, never `.env`).

## Entity-relationship diagrams (one per service database)

No cross-service foreign keys anywhere — a column referencing another service's entity is
annotated as an opaque reference (e.g. `"opaque -> user_db.users.id"`), not a real FK,
since that would violate the database-per-service boundary.

### `user_db`

```mermaid
erDiagram
    USERS ||--o{ REFRESH_TOKENS : has
    USERS ||--o{ ADDRESSES : has

    USERS {
        string id PK
        string email UK
        string hashed_password
        string role
        string full_name
        string phone_number UK
        boolean email_verified
        boolean phone_verified
        boolean is_blocked
        datetime created_at
        datetime updated_at
    }
    REFRESH_TOKENS {
        string id PK "lookup_id, see sfo_auth.tokens"
        string user_id "same DB, but not an enforced FK"
        string token_hash
        datetime expires_at
        datetime revoked_at
        datetime created_at
    }
    ADDRESSES {
        string id PK
        string user_id FK
        string label
        string line1
        string line2
        string city
        float lat
        float lng
        boolean is_default
        datetime created_at
    }
```

### `restaurant_db`

```mermaid
erDiagram
    RESTAURANTS ||--o{ MENU_CATEGORIES : has
    RESTAURANTS ||--o{ MENU_ITEMS : has
    MENU_CATEGORIES ||--o{ MENU_ITEMS : groups
    RESTAURANTS ||--o{ PROMOTIONS : issues
    RESTAURANTS ||--o{ RESTAURANT_STATUS_HISTORY : "audit trail"
    RESTAURANTS ||--o{ STOCK_RESERVATIONS : holds
    PROMOTIONS ||--o{ PROMOTION_REDEMPTIONS : "redeemed by"

    RESTAURANTS {
        string id PK
        string admin_user_id "opaque -> user_db.users.id"
        string name
        string address
        string city
        float lat
        float lng
        string contact_phone
        string cuisine_type
        string status "pending_approval | active | suspended"
        boolean is_accepting_orders
        int max_concurrent_orders
        int active_order_count "reserved, not yet picked up"
        int avg_prep_time_minutes
        datetime created_at
    }
    MENU_CATEGORIES {
        string id PK
        string restaurant_id FK
        string name
    }
    MENU_ITEMS {
        string id PK
        string restaurant_id FK
        string category_id FK
        string name
        string description
        decimal price
        boolean is_available
        int stock_count
        int version "optimistic lock"
        datetime created_at
    }
    PROMOTIONS {
        string id PK
        string restaurant_id FK
        string code "unique per restaurant, not globally"
        string discount_type
        decimal discount_value
        datetime valid_from
        datetime valid_until
        int max_uses
        int times_used
        boolean is_active
        datetime created_at
    }
    RESTAURANT_STATUS_HISTORY {
        string id PK
        string restaurant_id FK
        string from_status "null = onboarding"
        string to_status
        string actor_id "opaque -> user_db.users.id"
        string actor_role
        string reason
        datetime created_at
    }
    STOCK_RESERVATIONS {
        string order_id PK "opaque -> order_db.orders.id; makes reserve/release idempotent"
        string restaurant_id FK
        json items "menu_item_id + quantity taken"
        string status "reserved | released | consumed"
        datetime created_at
        datetime updated_at
    }
    PROMOTION_REDEMPTIONS {
        string order_id PK "opaque -> order_db.orders.id"
        string promotion_id FK
        string status "redeemed | released"
        datetime created_at
        datetime updated_at
    }
```

A release that arrives before its reserve leaves a `released` row (`restaurant_id` /
`promotion_id` null), so a late reserve is a no-op.

### `order_db`

```mermaid
erDiagram
    ORDERS ||--o{ ORDER_ITEMS : contains
    ORDERS ||--o{ ORDER_STATUS_HISTORY : "audit trail"

    ORDERS {
        string id PK
        int order_number UK "human-facing sequential ID"
        string customer_id "opaque -> user_db.users.id"
        string restaurant_id "opaque -> restaurant_db.restaurants.id"
        string restaurant_admin_id "snapshot from the quote: who may accept"
        float restaurant_lat "snapshot: pickup point, delivery fee"
        float restaurant_lng
        string status
        string delivery_address_text "snapshotted, not a live ref"
        float delivery_lat
        float delivery_lng
        string special_instructions
        decimal subtotal
        decimal tax_amount
        decimal delivery_fee
        decimal discount_amount
        string promo_code
        decimal total_amount
        string payment_method "card_simulated | card_simulated_decline"
        decimal refunded_amount
        datetime refunded_at
        string status_reason
        string idempotency_key "UK with customer_id"
        string request_hash "detects key reuse with a different body"
        int version "optimistic lock"
        datetime created_at
        datetime updated_at
        datetime confirmed_at
        datetime rejected_at
        datetime cancelled_at
        datetime assigned_at
        datetime picked_up_at
        datetime delivered_at
    }
    ORDER_ITEMS {
        string id PK
        string order_id FK
        string menu_item_id "opaque -> restaurant_db.menu_items.id"
        string item_name_snapshot "captured at order time"
        int quantity
        decimal unit_price "from restaurant-service, never the client"
        string special_instructions
    }
    ORDER_STATUS_HISTORY {
        string id PK
        string order_id FK
        string from_status "null = creation"
        string to_status
        string actor_id "null = system/saga"
        string actor_role
        string reason
        datetime created_at
    }
```

### `delivery_db`

```mermaid
erDiagram
    RIDERS ||--o{ DELIVERIES : "assigned to"
    RIDERS ||--o{ RIDER_VERIFICATION_HISTORY : "audit trail"
    DELIVERIES ||--o{ DELIVERY_OFFERS : "offered to"
    RIDERS ||--o{ DELIVERY_OFFERS : receives
    DELIVERIES ||--o{ DELIVERY_STATUS_HISTORY : "audit trail"

    RIDERS {
        string id PK
        string user_id UK "opaque -> user_db.users.id"
        string status "available | busy | offline"
        string verification_status "pending_approval | approved | suspended"
        string vehicle_type
        string license_plate
        float last_lat "written at most every 30s; live position is in Redis"
        float last_lng
        datetime last_location_at
        datetime created_at
    }
    DELIVERIES {
        string id PK
        string order_id UK "opaque -> order_db.orders.id"
        string customer_id "opaque -> user_db.users.id, for ownership checks"
        string rider_id FK "current offer or assignment"
        string status "pending_assignment | offered | assigned | picked_up | delivered | cancelled"
        float pickup_lat "snapshot at creation"
        float pickup_lng
        float dropoff_lat
        float dropoff_lng
        float distance_km
        datetime ready_at "due: confirmation + prep time; the real time once marked"
        datetime food_ready_at "set when the restaurant marks the food ready"
        datetime offer_expires_at
        datetime pickup_eta
        datetime dropoff_eta
        datetime assigned_at
        datetime picked_up_at
        datetime delivered_at
        datetime cancelled_at
        int reassignment_count
        int version "optimistic lock"
        datetime created_at
    }
    RIDER_VERIFICATION_HISTORY {
        string id PK
        string rider_id FK
        string from_status "null = registration"
        string to_status
        string actor_id
        string actor_role
        string reason
        datetime created_at
    }
    DELIVERY_OFFERS {
        string id PK
        string delivery_id FK
        string rider_id FK
        string status "pending | accepted | declined | expired | dropped | cancelled | completed"
        float distance_km "rider to pickup"
        datetime offered_at
        datetime expires_at
        datetime responded_at
    }
    DELIVERY_STATUS_HISTORY {
        string id PK
        string delivery_id FK
        string from_status "null = created"
        string to_status
        string rider_id
        string reason
        datetime created_at
    }
```

High-frequency rider location pings live in MongoDB, not this diagram —
the live position and the assignment pool are in Redis (`rider:{id}:location`, GEO set
`riders:available`), and `riders.last_lat/last_lng` is a throttled copy:

```mermaid
erDiagram
    RIDER_LOCATION_PINGS {
        string _id PK "sfo_common.new_id(), not a Mongo ObjectId"
        string rider_id "opaque -> delivery_db.riders.id"
        float lat
        float lng
        datetime recorded_at "TTL index, expires after 24h"
    }
```

### `payment_db`

```mermaid
erDiagram
    PAYMENTS ||--o{ REFUNDS : "refunded by"

    PAYMENTS {
        string id PK
        string order_id UK "opaque -> order_db.orders.id"
        string customer_id "opaque -> user_db.users.id, for ownership checks"
        decimal amount
        string status "authorized | captured | voided | refunded | declined"
        string payment_method
        string failure_reason
        decimal refunded_amount "sum of refunds, never above amount"
        string idempotency_key UK "= order_id: one payment per order"
        datetime created_at
        datetime authorized_at
        datetime captured_at
        datetime voided_at
        datetime refunded_at
    }
    REFUNDS {
        string id PK "refund workflow ID: a retried refund is a no-op"
        string payment_id FK
        decimal amount
        string reason
        datetime created_at
    }
```

### `notification_db`

```mermaid
erDiagram
    NOTIFICATIONS {
        string id PK
        string user_id "opaque -> user_db.users.id"
        string recipient_role "customer | restaurant_admin | rider"
        string event_id "the event that caused it"
        string related_order_id "opaque -> order_db.orders.id"
        string type
        string channel "in_app | email | sms"
        string content
        string status "pending | sent | failed"
        int retry_count
        string last_error
        datetime created_at
        datetime last_attempt_at
        datetime sent_at
        datetime read_at
    }
    PROCESSED_EVENTS {
        string event_id PK "Kafka event ID - consumer dedup"
        string consumer
        datetime processed_at
    }
```

`processed_events` is written in the same transaction as the notifications an event
creates, so a redelivered event creates nothing.

### `analytics` (MongoDB, analytics-service)

```mermaid
erDiagram
    ORDER_FACTS {
        string _id PK "order ID"
        int order_number
        string customer_id
        string restaurant_id
        string restaurant_admin_id
        decimal total_amount
        datetime placed_at "$min - first wins"
        datetime sent_to_restaurant_at
        datetime confirmed_at
        datetime rejected_at
        string reject_reason
        datetime cancelled_at
        string cancel_reason
        string cancelled_from "status it was cancelled in"
        datetime assigned_at
        datetime picked_up_at
        datetime delivered_at
        string delivery_id "current delivery"
        string delivery_rider_id
        datetime delivery_offered_at
        datetime delivery_assigned_at
        datetime delivery_ended_at
        array reassignments "event IDs, $addToSet"
        decimal total_refunded "$max"
    }
    RIDER_SHIFT_FACTS {
        string _id PK "event ID"
        string rider_id
        string rider_user_id
        bool on_shift
        string reason
        datetime at
    }
    FAILED_EVENTS {
        string _id PK "dlq topic:partition:offset"
        string original_topic
        string consumer_group
        string event_type
        string error_type
        string error
        datetime at
    }
```

Non-authoritative: everything here is rebuilt by replaying the Kafka topics.

### Qdrant collections (ai-service search index)

Not a database of record: every point is rebuilt from restaurant-service and
order-service by `python -m app.reindex`. Each collection has two named vectors on the
same point — `dense` (bge-base-en-v1.5, 768-d, cosine) and `bm25` (sparse, IDF computed
by Qdrant) — and a payload; ⚑ marks a payload index (used by filters).

```mermaid
erDiagram
    MENU_ITEMS {
        uuid id PK "uuid5(menu_item:ID)"
        vector dense "768-d cosine"
        sparse bm25 "IDF modifier"
        string menu_item_id
        string restaurant_id "⚑"
        string restaurant_name
        string restaurant_status "⚑ active only in search"
        string cuisine "⚑ group_by for kind=cuisine"
        string city "⚑"
        geo location "⚑ radius filter"
        string category
        string name
        string description
        float price "⚑ PKR"
        array dietary_tags "⚑"
        int spice_level "⚑"
        int calories
        bool is_available "⚑"
        bool in_stock "⚑"
        bool deleted "⚑ tombstone: no vectors"
        int source_version "⚑ catalog_version"
        string text "what was embedded"
    }
    RESTAURANTS {
        uuid id PK "uuid5(restaurant:ID)"
        vector dense
        sparse bm25
        string restaurant_id "⚑"
        string name
        string restaurant_status "⚑"
        string cuisine "⚑"
        string city "⚑"
        geo location "⚑"
        string address
        string description
        bool is_accepting_orders
        int avg_prep_time_minutes
        float avg_rating "⚑ set without re-embedding"
        int review_count
        int source_version "⚑"
        string text
    }
    REVIEWS {
        uuid id PK "uuid5(review:order_id:chunk)"
        vector dense
        sparse bm25
        string order_id "⚑ the reviewed order"
        string restaurant_id "⚑"
        string restaurant_name
        string restaurant_status "⚑"
        string city "⚑ from the restaurant point"
        geo location "⚑"
        int rating "⚑"
        array item_ids
        datetime created_at
        int chunk "~220 words, 40 overlap"
        int chunks
        int source_version "⚑"
        string text
    }
    ORDER_HISTORY {
        uuid id PK "uuid5(order:ID) or uuid5(customer_summary:ID)"
        vector dense
        sparse bm25
        string doc_type "⚑ order | customer_summary"
        string customer_id "⚑ history search is filtered to the caller"
        string order_id
        string restaurant_id "⚑"
        string restaurant_name
        array items "order: names + quantities"
        float total_amount
        datetime delivered_at "⚑ order_by for the summary"
        int order_count "summary: all orders"
        int profile_orders "summary: built from ≤ 50 latest"
        array top_cuisines "summary"
        array top_dishes "summary"
        float average_spend "summary"
        string text
    }
    RESTAURANTS ||--o{ MENU_ITEMS : "restaurant_id (payload, not a FK)"
    RESTAURANTS ||--o{ REVIEWS : "restaurant_id"
    RESTAURANTS ||--o{ ORDER_HISTORY : "restaurant_id"
```

Collection names are `{kind}__{model}_r{revision}` (live: `menu_items__bge_base_en_v1_5_r1`).
`ai_db` (Postgres) exists but has no tables yet: conversations, content drafts and the
AI interaction log arrive with Week 5.

### `ai_db` (ai-service)

The assistant's own records. Customer text is stored redacted (`app/privacy.py`); events
and traces carry no text (B5-D8, B5-D37).

```mermaid
erDiagram
    CONVERSATIONS ||--o{ CONVERSATION_TURNS : has
    CONVERSATIONS ||--o{ AI_INTERACTIONS : "logged as"
    AI_INTERACTIONS ||--o| CONTENT_DRAFTS : "generated"
    CONVERSATIONS {
        string id PK
        string user_id "the customer; only they can continue it"
        text summary "older turns folded in"
        int turn_count
        int summarized_seq
        timestamptz busy_until "one turn at a time (B5-D24)"
    }
    CONVERSATION_TURNS {
        string id PK
        string conversation_id FK
        int seq
        string role "user | assistant"
        text content "redacted"
        json meta "status, card IDs, last search"
    }
    AI_INTERACTIONS {
        string id PK
        string user_id
        string kind "chat | order_explain | content"
        string conversation_id
        string intent
        string status "answered | refused | degraded | interrupted | error"
        string prompt_version
        string provider
        string model
        int input_tokens
        int output_tokens
        numeric cost_usd
        int latency_ms
        int first_output_ms
        string error_code
        json steps "tokens and ms per graph step"
        json rejections "what the check caught"
    }
    CONTENT_DRAFTS {
        string id PK
        string restaurant_id
        string requested_by
        string kind
        json params
        string status "pending | generating | ready | applying | accepted | rejected | failed"
        json output
        string error
        json applied "menu_item_id / promotion_id"
        string interaction_id
        int attempts
    }
```

Plus `outbox_events` (the shared shape below), relayed by ai-worker to `ai-events`.

### `outbox_events` (shared shape, present in `restaurant_db`/`order_db`/`delivery_db`/`payment_db`)

```mermaid
erDiagram
    OUTBOX_EVENTS {
        string id PK
        string aggregate_id "Kafka partition key"
        string event_type
        json payload
        string correlation_id
        datetime created_at
        datetime dispatched_at "null until relayed (partial index)"
        string trace_context "writer's W3C traceparent"
        int publish_attempts "failed publishes"
        string last_error
    }
```

restaurant-service writes catalog events to it since Week 4 (relayed by
`restaurant-worker` to `restaurant-events`).
