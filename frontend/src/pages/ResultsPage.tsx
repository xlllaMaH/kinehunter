import { Select, Stack, Text, Title } from "@mantine/core";
import { useState } from "react";

import { JOB_STATUS, view } from "../labels";
import { useJobs } from "../jobs/queries";
import { ResultsView } from "../results/ResultsView";
import { useStream } from "../stream/StreamContext";

/** Общая страница результатов: выбираем задание и смотрим его таблицу. По умолчанию то
 * задание, которое сейчас идёт, иначе самое новое. */
export function ResultsPage() {
  const { data, isLoading } = useJobs(null, 0);
  const { snapshot } = useStream();
  const [picked, setPicked] = useState<string | null>(null);

  const jobs = data?.items ?? [];
  const activeId = snapshot?.jobs[0]?.id;
  const defaultId = jobs.find((j) => j.id === activeId)?.id ?? jobs[0]?.id;
  const selected = jobs.find((j) => String(j.id) === picked) ?? jobs.find((j) => j.id === defaultId);

  return (
    <Stack>
      <Title order={2}>Результаты</Title>
      {isLoading && <Text c="dimmed">Загрузка…</Text>}
      {data && jobs.length === 0 && <Text c="dimmed">Заданий пока нет, результатов тоже.</Text>}
      {selected && (
        <>
          <Select
            label="Задание"
            data={jobs.map((j) => ({
              value: String(j.id),
              label: `${j.name} (${view(JOB_STATUS, j.status).label})`,
            }))}
            value={String(selected.id)}
            onChange={setPicked}
            allowDeselect={false}
            w={{ base: "100%", sm: 420 }}
          />
          {/* key: при смене задания фильтры и страница начинаются заново */}
          <ResultsView key={selected.id} jobId={selected.id} jobStatus={snapshot?.jobs.find((j) => j.id === selected.id)?.status ?? selected.status} />
        </>
      )}
    </Stack>
  );
}
