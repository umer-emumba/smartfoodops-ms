// The customer's food assistant: a drawer on every customer page. Sends the
// restaurant on screen (menu page) and the default saved address with each
// question; shows the stream as it comes — status, then cards, then words.
import { Badge, Button, Card, Drawer, Group, Loader, ScrollArea, Stack, Text, Textarea } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useEffect, useRef, useState } from "react";
import { matchPath, useLocation, useNavigate } from "react-router-dom";
import { ask, cartLink, newConversation, stop, useChat, type ChatMessage, type DishCard } from "./ai";
import { get } from "./api";
import type { Address } from "./types";
import { money } from "./ui";

const STAGES: Record<string, string> = {
  sending: "Sending…",
  understanding: "Understanding the question…",
  searching: "Searching the menus…",
  choosing: "Choosing dishes…",
  checking: "Checking prices and stock…",
  writing: "Writing…",
  checking_order: "Looking at your order…",
};

const STATUS_COLORS: Record<string, string> = {
  degraded: "yellow",
  refused: "gray",
  interrupted: "orange",
  error: "red",
};

const EXAMPLES = ["Something spicy under 1500", "A light vegetarian lunch", "Where is my order?"];

export default function Assistant({ opened, onClose }: { opened: boolean; onClose: () => void }) {
  const chat = useChat();
  const location = useLocation();
  const navigate = useNavigate();
  const [input, setInput] = useState("");
  const [home, setHome] = useState<Address | null>(null);
  const bottom = useRef<HTMLDivElement>(null);
  const restaurantId = matchPath("/customer/restaurants/:id", location.pathname)?.params.id;

  useEffect(() => {
    if (!opened || home) return;
    get<Address[]>("/v1/users/me/addresses")
      .then((list) => setHome(list.find((a) => a.is_default) ?? list[0] ?? null))
      .catch(() => {});
  }, [opened, home]);
  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "end" }); // returns a Promise in newer browsers: not a cleanup
  }, [chat.messages]);

  const send = (text: string) => {
    if (!text.trim() || chat.busy) return;
    setInput("");
    void ask(text.trim(), {
      ...(restaurantId ? { restaurant_id: restaurantId } : {}),
      ...(home ? { lat: home.lat, lng: home.lng } : {}),
    });
  };

  // Closing the drawer mid-answer leaves the conversation (saved as interrupted).
  const close = () => {
    stop();
    onClose();
  };

  const addToCart = (message: ChatMessage, dishes: DishCard[]) => {
    navigate(cartLink(dishes[0].restaurant_id, dishes, message.interactionId));
    notifications.show({ color: "green", message: `Added to your ${dishes[0].restaurant_name} cart` });
    onClose(); // the answer is complete or keeps streaming in the background
  };

  return (
    <Drawer
      opened={opened}
      onClose={close}
      position="right"
      size={440}
      title={
        <Group gap="xs">
          <Text fw={700}>Food assistant</Text>
          {restaurantId && <Badge variant="light">this restaurant</Badge>}
        </Group>
      }
      styles={{ body: { height: "calc(100% - 60px)", display: "flex", flexDirection: "column" } }}
    >
      <ScrollArea flex={1} offsetScrollbars>
        <Stack gap="sm">
          {chat.messages.length === 0 && (
            <>
              <Text c="dimmed" size="sm">
                Ask for dishes in your own words — taste, budget, diet, what to avoid — or about your latest order.
              </Text>
              <Group gap="xs">
                {EXAMPLES.map((e) => (
                  <Button key={e} size="compact-xs" variant="light" onClick={() => send(e)}>
                    {e}
                  </Button>
                ))}
              </Group>
            </>
          )}
          {chat.messages.map((m, i) =>
            m.role === "user" ? (
              <Card key={i} padding="xs" bg="blue.0" ml="xl">
                <Text size="sm">{m.text}</Text>
              </Card>
            ) : (
              <Answer key={i} message={m} onAdd={addToCart} onOpen={(id) => { navigate(`/customer/restaurants/${id}`); onClose(); }} />
            ),
          )}
          <div ref={bottom} />
        </Stack>
      </ScrollArea>
      <Stack gap={6} mt="sm">
        <Textarea
          placeholder="e.g. something spicy, no beef, under 1500"
          autosize
          minRows={1}
          maxRows={4}
          maxLength={500}
          value={input}
          onChange={(e) => setInput(e.currentTarget.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              send(input);
            }
          }}
        />
        <Group justify="space-between">
          <Button variant="subtle" size="compact-sm" disabled={chat.messages.length === 0} onClick={newConversation}>
            New conversation
          </Button>
          {chat.busy ? (
            <Button color="orange" variant="light" size="compact-sm" onClick={stop}>
              Stop
            </Button>
          ) : (
            <Button size="compact-sm" disabled={!input.trim()} onClick={() => send(input)}>
              Send
            </Button>
          )}
        </Group>
      </Stack>
    </Drawer>
  );
}

function Answer({
  message: m,
  onAdd,
  onOpen,
}: {
  message: ChatMessage;
  onAdd: (m: ChatMessage, dishes: DishCard[]) => void;
  onOpen: (restaurantId: string) => void;
}) {
  const dishes = m.dishes ?? [];
  const oneRestaurant = dishes.length > 1 && dishes.every((d) => d.restaurant_id === dishes[0].restaurant_id);
  return (
    <Stack gap={6} mr="md">
      {!m.done && (
        <Group gap={6}>
          <Loader size="xs" />
          <Text size="xs" c="dimmed">
            {STAGES[m.stage ?? ""] ?? m.stage}
          </Text>
        </Group>
      )}
      {dishes.map((d) => (
        <Card key={d.item_id} withBorder padding="xs">
          <Group justify="space-between" wrap="nowrap" align="start">
            <div>
              <Text size="sm" fw={600}>
                {d.quantity > 1 && `${d.quantity} × `}
                {d.name}
              </Text>
              <Text size="xs" c="dimmed">
                {d.restaurant_name}
                {d.spice_level != null && ` · spice ${d.spice_level}/3`}
                {d.dietary_tags.length > 0 && ` · ${d.dietary_tags.join(", ")}`}
              </Text>
              {d.reason && <Text size="xs">{d.reason}</Text>}
              {d.busy && (
                <Badge size="xs" color="orange" variant="light">
                  kitchen busy
                </Badge>
              )}
            </div>
            <Stack gap={4} align="end">
              <Text size="sm">{money(d.price)}</Text>
              <Button size="compact-xs" onClick={() => onAdd(m, [d])}>
                Add
              </Button>
            </Stack>
          </Group>
        </Card>
      ))}
      {oneRestaurant && (
        <Button size="compact-xs" variant="light" onClick={() => onAdd(m, dishes)}>
          Add all to cart · {money(dishes.reduce((s, d) => s + d.price * d.quantity, 0))}
        </Button>
      )}
      {m.restaurants?.map((r) => (
        <Card key={r.restaurant_id} withBorder padding="xs">
          <Group justify="space-between" wrap="nowrap">
            <div>
              <Text size="sm" fw={600}>
                {r.name}
              </Text>
              <Text size="xs" c="dimmed">
                {r.cuisine}
                {r.avg_rating != null && ` · ★ ${r.avg_rating.toFixed(1)} (${r.review_count})`}
                {r.busy && " · busy"}
              </Text>
              {r.dishes.length > 0 && <Text size="xs">{r.dishes.join(", ")}</Text>}
            </div>
            <Button size="compact-xs" variant="default" onClick={() => onOpen(r.restaurant_id)}>
              Menu
            </Button>
          </Group>
        </Card>
      ))}
      {m.notes?.map((n) => (
        <Text key={n} size="xs" c="dimmed">
          {n}
        </Text>
      ))}
      {m.text && (
        <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
          {m.text}
        </Text>
      )}
      {m.status && STATUS_COLORS[m.status] && (
        <Badge size="xs" color={STATUS_COLORS[m.status]} variant="light">
          {m.status}
        </Badge>
      )}
    </Stack>
  );
}
