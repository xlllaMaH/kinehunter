import { Select, Stack, Text, Title } from "@mantine/core";
import { useState } from "react";
import type { ReactNode } from "react";

import { useJobs } from "../jobs/queries";
import { JOB_STATUS, view } from "../labels";
import { useStream } from "../stream/StreamContext";

interface Props {
  title: string;
  emptyText: string;
  /** Что показать для выбранного задания; статус уже с учётом живых данных. */
  children: (job: { id: number; status: string }) => ReactNode;
}

/** Общая страница «по заданию»: выбираем задание и смотрим его данные. По умолчанию то задание,
 * которое сейчас идёт, иначе самое новое. При смене задания содержимое начинается заново. */
export function JobScope({ title, emptyText, children }: Props) {
  const { data, isLoading } = useJobs(null, 0);
  const { snapshot } = useStream();
  const [picked, setPicked] = useState<string | null>(null);

  const jobs = data?.items ?? [];
  const activeId = snapshot?.jobs[0]?.id;
  const defaultId = jobs.find((j) => j.id === activeId)?.id ?? jobs[0]?.id;
  const selected = jobs.find((j) => String(j.id) === picked) ?? jobs.find((j) => j.id === defaultId);
  const liveStatus = selected ? snapshot?.jobs.find((j) => j.id === selected.id)?.status : undefined;

  return (
    <Stack>
      <Title order={2}>{title}</Title>
      {isLoading && <Text c="dimmed">Загрузка…</Text>}
      {data && jobs.length === 0 && <Text c="dimmed">{emptyText}</Text>}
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
          <div key={selected.id}>{children({ id: selected.id, status: liveStatus ?? selected.status })}</div>
        </>
      )}
    </Stack>
  );
}
