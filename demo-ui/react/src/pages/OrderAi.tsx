// The customer's AI and review cards on the order page.
import { Badge, Button, Card, Group, Loader, Rating, Stack, Text, Textarea, Title } from "@mantine/core";
import { useEffect, useRef, useState } from "react";
import { stream } from "../ai";
import { api, ApiError, get, type Page } from "../api";
import { run, showError } from "../hooks";
import type { Order } from "../types";

const QUESTION: Record<string, string> = {
  cancelled: "Why was my order cancelled?",
  rejected: "Why was my order rejected?",
  delivered: "Explain this order",
};

// "Why is my order late?": the reason is worked out in code from the order's
// own records (shown as facts); the model only words it, streamed.
export function ExplainOrder({ order }: { order: Order }) {
  const [facts, setFacts] = useState<{ situation: string; facts: string[] } | null>(null);
  const [text, setText] = useState("");
  const [running, setRunning] = useState(false);
  const [stage, setStage] = useState("");
  const controller = useRef<AbortController | null>(null);
  useEffect(() => () => controller.current?.abort(), []);

  const explain = async () => {
    controller.current = new AbortController();
    setFacts(null);
    setText("");
    setRunning(true);
    try {
      await stream(
        "GET",
        `/v1/ai/orders/${order.id}/explain`,
        undefined,
        (e) => {
          if (e.type === "status") setStage(e.stage);
          if (e.type === "facts") setFacts({ situation: e.situation, facts: e.facts });
          if (e.type === "token") setText((t) => t + e.text);
          if (e.type === "error") setText((t) => t || e.message);
        },
        controller.current.signal,
      );
    } catch (error) {
      if ((error as Error).name !== "AbortError") showError(error);
    } finally {
      setRunning(false);
    }
  };

  const refunded = order.refunded_amount > 0;
  return (
    <Card withBorder>
      <Group justify="space-between" mb={facts || text ? "xs" : 0}>
        <Title order={5}>Ask about this order</Title>
        <Button size="compact-sm" color="grape" variant="light" loading={running} onClick={explain}>
          {refunded ? "Why was I refunded?" : (QUESTION[order.status] ?? "Why is my order late?")}
        </Button>
      </Group>
      {running && !text && (
        <Group gap={6}>
          <Loader size="xs" />
          <Text size="xs" c="dimmed">
            {stage === "writing" ? "Writing…" : "Looking at your order…"}
          </Text>
        </Group>
      )}
      {text && (
        <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
          {text}
        </Text>
      )}
      {facts && (
        <Stack gap={2} mt="xs">
          <Group gap={6}>
            <Text size="xs" c="dimmed">
              Based on
            </Text>
            <Badge size="xs" variant="outline">
              {facts.situation.replaceAll("_", " ")}
            </Badge>
          </Group>
          {facts.facts.map((f) => (
            <Text key={f} size="xs" c="dimmed">
              • {f}
            </Text>
          ))}
        </Stack>
      )}
    </Card>
  );
}

interface Review {
  order_id: string;
  rating: number;
  text: string;
  created_at: string;
}

// One review per delivered order. Reviews are listed per restaurant, so look
// for this order's in the first few pages.
async function findReview(order: Order): Promise<Review | null> {
  let cursor: string | null | undefined = null;
  for (let page = 0; page < 5; page++) {
    const q: string = cursor ? `&cursor=${encodeURIComponent(cursor)}` : "";
    const data: Page<Review> = await get<Page<Review>>(`/v1/restaurants/${order.restaurant_id}/reviews?limit=100${q}`);
    const mine = data.items.find((r) => r.order_id === order.id);
    if (mine) return mine;
    cursor = data.next_cursor;
    if (!cursor) return null;
  }
  return null;
}

export function ReviewOrder({ order }: { order: Order }) {
  const [review, setReview] = useState<Review | null | undefined>(undefined);
  const [rating, setRating] = useState(5);
  const [text, setText] = useState("");
  useEffect(() => {
    findReview(order).then(setReview, () => setReview(null));
  }, [order]);

  const submit = async () => {
    try {
      const saved = await api<Review>("POST", `/v1/restaurants/${order.restaurant_id}/reviews`, {
        order_id: order.id,
        rating,
        text,
      });
      setReview(saved);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) setReview(await findReview(order));
      await run(() => Promise.reject(error));
    }
  };

  if (review === undefined) return null;
  return (
    <Card withBorder>
      <Title order={5} mb="xs">
        Your review
      </Title>
      {review ? (
        <Stack gap={4}>
          <Rating value={review.rating} readOnly />
          <Text size="sm">{review.text}</Text>
        </Stack>
      ) : (
        <Stack gap="xs">
          <Rating value={rating} onChange={setRating} />
          <Textarea
            placeholder="How was the food? (shown to other customers and used by search)"
            maxLength={4000}
            autosize
            minRows={2}
            value={text}
            onChange={(e) => setText(e.currentTarget.value)}
          />
          <Group>
            <Button size="compact-sm" disabled={!text.trim()} onClick={submit}>
              Post review
            </Button>
          </Group>
        </Stack>
      )}
    </Card>
  );
}
