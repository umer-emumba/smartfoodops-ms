// The AI streams (ai-service via the gateway): the chat (POST) and order
// explanations (GET). EventSource can only GET and can't send headers, so
// these use fetch and read the body as Server-Sent Events themselves.
import { useSyncExternalStore } from "react";
import { ApiError, getSession, refreshAccess } from "./api";
import { GATEWAY } from "./config";

export interface AiEvent {
  type: string;
  [key: string]: any;
}

function open(method: string, path: string, body: unknown, signal: AbortSignal) {
  const headers: Record<string, string> = {
    Authorization: `Bearer ${getSession()?.access_token}`,
    Accept: "text/event-stream",
  };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  return fetch(GATEWAY + path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
}

// Calls `onEvent` for each event until the stream ends. Errors known before
// the stream starts (401 / 403 / 404 / 409 / 422) throw an ApiError with the
// API's message; aborting `signal` closes the connection, which the server
// treats as the customer leaving.
export async function stream(
  method: string,
  path: string,
  body: unknown,
  onEvent: (e: AiEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  let resp = await open(method, path, body, signal);
  if (resp.status === 401 && (await refreshAccess())) resp = await open(method, path, body, signal);
  if (!resp.ok || !resp.body) {
    const data = await resp.json().catch(() => null);
    throw new ApiError(data?.error?.message ?? `HTTP ${resp.status}`, resp.status);
  }
  const reader = resp.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    let end: number;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      // `: heartbeat` comments have no data line and are skipped.
      const data = block
        .split("\n")
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(5).trimStart())
        .join("\n");
      if (data) onEvent(JSON.parse(data) as AiEvent);
    }
  }
}

// --- The assistant's conversation ---
// Kept here, outside React, so an answer keeps streaming (and the history
// stays) while the customer moves between pages.

export interface DishCard {
  item_id: string;
  restaurant_id: string;
  name: string;
  restaurant_name: string;
  price: number;
  quantity: number;
  reason: string;
  spice_level: number | null;
  dietary_tags: string[];
  busy: boolean;
}

export interface RestaurantCard {
  restaurant_id: string;
  name: string;
  cuisine: string | null;
  avg_rating: number | null;
  review_count: number;
  busy: boolean;
  dishes: string[];
  reason: string;
}

export interface ChatMessage {
  role: "user" | "assistant";
  text: string;
  stage?: string; // while answering: the last status stage
  dishes?: DishCard[];
  restaurants?: RestaurantCard[];
  notes?: string[];
  status?: string; // answered | refused | degraded | interrupted | error
  interactionId?: string | null; // tags an order started from this answer's cards
  done?: boolean;
}

export interface ChatContext {
  restaurant_id?: string;
  lat?: number;
  lng?: number;
}

interface ChatState {
  conversationId: string | null;
  messages: ChatMessage[];
  busy: boolean;
}

let state: ChatState = { conversationId: null, messages: [], busy: false };
let controller: AbortController | null = null;
const listeners = new Set<() => void>();

function set(patch: Partial<ChatState>) {
  state = { ...state, ...patch };
  listeners.forEach((l) => l());
}

function updateLast(patch: Partial<ChatMessage> | ((m: ChatMessage) => Partial<ChatMessage>)) {
  const messages = [...state.messages];
  const last = messages[messages.length - 1];
  if (!last) return; // the conversation was cleared
  messages[messages.length - 1] = { ...last, ...(typeof patch === "function" ? patch(last) : patch) };
  set({ messages });
}

export const useChat = () =>
  useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => state,
  );

export async function ask(message: string, context: ChatContext) {
  if (state.busy) return;
  const mine = new AbortController();
  controller = mine;
  // Updates from this request apply only while its conversation is still
  // the one on screen ("New conversation" mid-answer replaces it).
  const update: typeof updateLast = (patch) => {
    if (controller === mine) updateLast(patch);
  };
  set({
    busy: true,
    messages: [...state.messages, { role: "user", text: message }, { role: "assistant", text: "", stage: "sending" }],
  });
  try {
    await stream(
      "POST",
      "/v1/ai/chat",
      { message, conversation_id: state.conversationId, ...context },
      (e) => {
        switch (e.type) {
          case "status":
            update({ stage: e.stage });
            break;
          case "cards":
            // The ID comes with the cards, so Add works before the text ends.
            update({ dishes: e.dishes, restaurants: e.restaurants, notes: e.notes, interactionId: e.interaction_id });
            break;
          case "token":
            update((m) => ({ text: m.text + e.text }));
            break;
          case "done":
            if (controller === mine) set({ conversationId: e.conversation_id });
            update({ status: e.status, interactionId: e.interaction_id, done: true });
            break;
          case "error":
            update((m) => ({ text: m.text || e.message, status: "error", done: true }));
            break;
        }
      },
      mine.signal,
    );
    // The connection closed without `done` or `error`.
    if (controller === mine && !state.messages[state.messages.length - 1]?.done)
      update((m) => ({ text: m.text || "The answer stopped early.", status: "error", done: true }));
  } catch (error) {
    const stopped = (error as Error).name === "AbortError";
    update((m) => ({
      text: stopped ? m.text : m.text || (error as Error).message,
      status: stopped ? "interrupted" : "error",
      done: true,
    }));
  } finally {
    if (controller === mine) {
      controller = null;
      set({ busy: false });
    }
  }
}

// Leave mid-answer: the server saves the turn as interrupted.
export const stop = () => controller?.abort();

export function newConversation() {
  stop();
  controller = null; // the aborted request's late updates are dropped
  set({ conversationId: null, messages: [], busy: false });
}

// The menu page reads these to fill the cart from an answer's cards and to
// tag the order with the answer (`ai_interaction_id`, for AI analytics).
export const cartLink = (restaurantId: string, lines: { item_id: string; quantity: number }[], interactionId?: string | null) => {
  const params = new URLSearchParams({ add: lines.map((l) => `${l.item_id}:${l.quantity}`).join(",") });
  if (interactionId) params.set("ai", interactionId);
  return `/customer/restaurants/${restaurantId}?${params}`;
};
