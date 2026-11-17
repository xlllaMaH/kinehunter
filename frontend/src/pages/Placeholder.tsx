import { Text, Title } from "@mantine/core";

// Временная заглушка страницы: настоящие страницы приходят в задачах 7.05–7.09.
export function Placeholder({ title }: { title: string }) {
  return (
    <>
      <Title order={2}>{title}</Title>
      <Text c="dimmed" mt="sm">
        Страница в разработке.
      </Text>
    </>
  );
}
