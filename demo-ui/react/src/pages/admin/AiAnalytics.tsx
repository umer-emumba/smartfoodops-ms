// AI analytics for the system admin (GET /v1/analytics/ai): usage,
// questions asked / answered, order conversion after AI, recommendation
// acceptance, response time and engagement. Window: the last N days.
import { Card, Group, Progress, SegmentedControl, SimpleGrid, Stack, Table, Text, Title } from "@mantine/core";
import { useState, type ReactNode } from "react";
import { get } from "../../api";
import { useLoad } from "../../hooks";
import { Empty, percent } from "../../ui";

interface Timing {
  count: number;
  mean_ms: number | null;
  p95_ms: number | null;
  first_output_mean_ms: number | null;
  first_output_p95_ms: number | null;
}

interface AiMetrics {
  usage: { chat_turns: number; order_explanations: number; content_generations: number; users: number; conversations: number; per_day: { day: string; interactions: number }[] };
  questions: { asked: number; answered: number; answer_rate: number | null; by_status: Record<string, number>; by_intent: Record<string, number> };
  conversion: { users_shown_dishes: number; users_who_ordered_within_24h: number; conversion_rate: number | null; orders_from_ai_answers: number };
  recommendations: { answers_with_dishes: number; dish_cards_shown: number; dish_cards_ordered: number; acceptance_rate: number | null; answers_accepted: number; answer_acceptance_rate: number | null };
  response_time: Record<string, Timing>;
  engagement: {
    turns_per_conversation: number | null;
    follow_up_rate: number | null;
    returning_users: number;
    returning_user_rate: number | null;
    interrupted_rate: number | null;
    content_drafts_decided: number;
    content_drafts_accepted: number;
    content_acceptance_rate: number | null;
  };
}

const seconds = (ms: number | null) => (ms == null ? "—" : `${(ms / 1000).toFixed(1)} s`);

export default function AiAnalytics() {
  const [days, setDays] = useState("7");
  const { data } = useLoad(() => {
    const from = new Date(Date.now() - Number(days) * 86400000).toISOString();
    return get<AiMetrics>(`/v1/analytics/ai?from=${encodeURIComponent(from)}`);
  }, [days]);

  return (
    <Stack>
      <SegmentedControl
        w={300}
        value={days}
        onChange={setDays}
        data={[
          { value: "1", label: "24 h" },
          { value: "7", label: "7 days" },
          { value: "30", label: "30 days" },
        ]}
      />
      {!data ? (
        <Empty>Loading…</Empty>
      ) : (
        <>
          <Section title="Usage">
            <Stat label="Chat turns" value={data.usage.chat_turns} />
            <Stat label="Order explanations" value={data.usage.order_explanations} />
            <Stat label="Content drafts" value={data.usage.content_generations} />
            <Stat label="Users" value={data.usage.users} />
            <Stat label="Conversations" value={data.usage.conversations} />
          </Section>
          <Section title="Questions">
            <Stat label="Asked" value={data.questions.asked} />
            <Stat label="Answered" value={data.questions.answered} />
            <Stat label="Answer rate" value={percent(data.questions.answer_rate)} />
          </Section>
          <Section title="Orders after AI">
            <Stat label="Users shown dishes" value={data.conversion.users_shown_dishes} />
            <Stat label="Ordered within 24 h" value={data.conversion.users_who_ordered_within_24h} />
            <Stat label="Conversion rate" value={percent(data.conversion.conversion_rate)} />
            <Stat label="Orders from an AI answer" value={data.conversion.orders_from_ai_answers} />
          </Section>
          <Section title="Recommendations">
            <Stat label="Dish cards shown" value={data.recommendations.dish_cards_shown} />
            <Stat label="Dish cards ordered" value={data.recommendations.dish_cards_ordered} />
            <Stat label="Card acceptance" value={percent(data.recommendations.acceptance_rate)} />
            <Stat label="Answers acted on" value={percent(data.recommendations.answer_acceptance_rate)} />
          </Section>
          <Section title="Engagement">
            <Stat label="Turns / conversation" value={data.engagement.turns_per_conversation ?? "—"} />
            <Stat label="Follow-up rate" value={percent(data.engagement.follow_up_rate)} />
            <Stat label="Returning users" value={percent(data.engagement.returning_user_rate)} />
            <Stat label="Left mid-answer" value={percent(data.engagement.interrupted_rate)} />
            <Stat label="Drafts accepted" value={percent(data.engagement.content_acceptance_rate)} />
          </Section>
          <Card withBorder>
            <Title order={5} mb="xs">
              Response time
            </Title>
            <Table>
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Kind</Table.Th>
                  <Table.Th>Count</Table.Th>
                  <Table.Th>First output (mean / p95)</Table.Th>
                  <Table.Th>Full answer (mean / p95)</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {Object.entries(data.response_time).map(([kind, t]) => (
                  <Table.Tr key={kind}>
                    <Table.Td>{kind.replaceAll("_", " ")}</Table.Td>
                    <Table.Td>{t.count}</Table.Td>
                    <Table.Td>
                      {seconds(t.first_output_mean_ms)} / {seconds(t.first_output_p95_ms)}
                    </Table.Td>
                    <Table.Td>
                      {seconds(t.mean_ms)} / {seconds(t.p95_ms)}
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Card>
          <SimpleGrid cols={{ base: 1, md: 2 }}>
            <Bars title="Answers by status" counts={data.questions.by_status} />
            <Bars title="Questions by intent" counts={data.questions.by_intent} />
          </SimpleGrid>
        </>
      )}
    </Stack>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div>
      <Text fw={600} mb={4}>
        {title}
      </Text>
      <SimpleGrid cols={{ base: 2, md: 5 }}>{children}</SimpleGrid>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string | number }) {
  return (
    <Card withBorder padding="sm">
      <Text size="xs" c="dimmed">
        {label}
      </Text>
      <Text fw={700} size="lg">
        {value}
      </Text>
    </Card>
  );
}

function Bars({ title, counts }: { title: string; counts: Record<string, number> }) {
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  const max = Math.max(1, ...entries.map(([, n]) => n));
  return (
    <Card withBorder>
      <Title order={5} mb="xs">
        {title}
      </Title>
      {entries.length === 0 && <Text c="dimmed">None in this window</Text>}
      {entries.map(([key, n]) => (
        <Group key={key} gap="xs" wrap="nowrap">
          <Text size="xs" w={110}>
            {key.replaceAll("_", " ")}
          </Text>
          <Progress value={(n / max) * 100} flex={1} color="grape" />
          <Text size="xs" w={30}>
            {n}
          </Text>
        </Group>
      ))}
    </Card>
  );
}
