# React demo UI

A portal per role — customer, restaurant, rider, admin — for testing
SmartFoodOps by hand. Vite + React + TypeScript + Mantine. For testing and
demos only.

## Run

```bash
docker compose up -d                              # whole stack
uv run --group dev python scripts/seed.py         # once: demo accounts
cd demo-ui/react
npm install --legacy-peer-deps                    # once (npm 10.8 crashes on Vite 8's optional peers without it)
npm run dev                                       # http://localhost:5173
```

Pick a demo account on the login page. **Each browser tab keeps its own
login** (`sessionStorage`), so open one tab per role: customer, restaurant,
Rider 1, admin.

The dev server proxies `/v1` (REST and the live feeds) to the gateway at
`localhost:8080` (`vite.config.ts`), so the gateway needs no CORS entry for
this app.

**Local only.** The login page contains the seeded demo accounts' password
(the same dummy value as `scripts/seed.py`). The dev server listens on
`127.0.0.1`; never point it at a shared or real environment.

## What each portal does

| Portal | Features |
|---|---|
| Customer | Browse restaurants and menus, cart, saved addresses or typed coordinates, card approves/declines, promo code; order history; order page with live status, payment, delivery, ETAs, rider position, cancel; **Ask AI** (food assistant drawer: streamed cards and answer, *Add* puts a card in the cart and tags the order); "Why is my order late?" (streamed explanation with its facts); review a delivered order |
| Restaurant | Live board (accept / reject new orders, mark food ready); all orders by status; menu categories and items (price, stock, availability); promotions; analytics; **AI content** (drafts of menu descriptions, promotions, dish picks, messages, feedback summaries: accept / reject); settings (accepting orders, prep time); create a restaurant |
| Rider | Create a rider profile; go on shift near a restaurant or at coordinates; live offers with a countdown (accept / decline); held delivery: ride to restaurant, picked up, ride to customer, delivered, drop out |
| Admin | All orders (open one to refund, mark delivered, cancel); users (block / unblock); restaurants and riders (approve / suspend); platform analytics; **AI** analytics (usage, answers, conversion, acceptance, response time, engagement) |
| Everyone | Notifications (mark read); register a new customer, restaurant admin or rider |

## A full order

1. **Rider 1** tab: *Go on shift* (0.3 km from Demo Bistro).
2. **Customer** tab: open Demo Bistro, *Add* an item, *Place order*.
3. **Restaurant** tab → *Live orders*: *Accept*.
4. **Rider 1**: *Accept* the offer.
5. **Restaurant**: *Mark ready*.
6. **Rider 1**: *Ride to restaurant* → *Picked up* → *Ride to customer* → *Delivered*.
7. **Admin** → *Orders* → open the order → *Refund*.

The **Temporal UI** link on an order page shows the saga's steps.

## The AI features (Week 5)

Need the LLM settings in `services/ai-service/.env` (root README, *Assistant*).

1. **Customer** tab: *Ask AI* → "something spicy under 1500". Status, then dish
   cards, then the answer stream in. *Add* (or *Add all to cart*) opens that
   restaurant's menu with the dishes in the cart, marked *from an AI answer*;
   placing the order tags it with the answer (`ai_interaction_id`). *Stop* or
   closing the drawer mid-answer leaves it (saved as interrupted). Asked on a
   menu page, the question is about that restaurant.
2. **Customer** → an order → *Why is my order late?* (or *cancelled* /
   *refunded*): the facts the reason was worked out from, and the streamed
   wording. A delivered order also has *Your review*.
3. **Restaurant** → *AI content*: pick a kind → *Generate*; it shows *writing…*
   until ai-worker has it (checked every 2 s) → *Accept* (a description or a
   promotion is applied to the restaurant) or *Reject*.
4. **Admin** → *AI*: the AI analytics for the last 24 h / 7 / 30 days.

## Files

| File | What |
|---|---|
| `src/config.ts` | Gateway path, Temporal UI URL, demo accounts |
| `src/api.ts` | Login, tokens (refreshed once on 401), `fetch` through the gateway |
| `src/ai.ts` | The AI streams over `fetch` (POST chat, explain; EventSource can't POST or send the token header), the conversation store (kept outside React, so an answer survives page changes), cart links from cards |
| `src/Assistant.tsx` | The chat drawer |
| `src/hooks.ts` | `useLoad`, `usePaged` (cursor pages), `useFeed` (live feeds, `?access_token=`), `run` (toasts) |
| `src/ui.tsx` | Status badges, formatting |
| `src/pages/` | `Login`, `OrderDetail` (shared by customer, restaurant, admin), `Notifications`, `Analytics`, `OrderAi` (explanation, review), and a folder per portal (`restaurant/AiContent`, `admin/AiAnalytics`) |
