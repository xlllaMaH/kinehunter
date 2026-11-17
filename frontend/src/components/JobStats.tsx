import { SimpleGrid } from "@mantine/core";

import { formatBytes, formatEta, formatInt, formatNumber } from "../format";
import { CHUNK_STATUS, view } from "../labels";
import type { LiveJob } from "../stream/types";
import { StatCard } from "./StatCard";

const count = (map: Record<string, number>, key: string) => map[key] ?? 0;

function Chunks({ chunks }: { chunks: Record<string, number> }) {
  const parts = ["leased", "pending", "done", "failed"]
    .filter((key) => count(chunks, key) > 0 || key === "leased")
    .map((key) => `${view(CHUNK_STATUS, key).label} ${formatInt(count(chunks, key))}`);
  return <>{parts.join(" · ")}</>;
}

/** Плитки с цифрами активного задания. Всё посчитано сервером и пришло в потоке SSE. */
export function JobStats({ job }: { job: LiveJob }) {
  const endless = job.ids_total === null;
  return (
    <SimpleGrid cols={{ base: 2, sm: 3, lg: 4 }} spacing="sm">
      <StatCard label="Скорость" value={`${formatNumber(job.ids_per_s)} id/с`} />
      <StatCard label="Осталось (ETA)" value={endless ? "—" : formatEta(job.eta_s)} />
      <StatCard
        label="Скачано"
        value={formatBytes(job.bytes)}
        hint={`${formatInt(job.files)} файлов, ${formatBytes(job.bytes_per_s)}/с`}
      />
      <StatCard label="Найдено" value={formatInt(job.found)} />
      <StatCard label="Не найдено" value={formatInt(count(job.items, "not_found"))} />
      <StatCard label="Закрыто (403)" value={formatInt(count(job.items, "forbidden"))} />
      <StatCard label="Ошибки" value={formatInt(count(job.items, "failed"))} />
      <StatCard label="Скачивается" value={formatInt(count(job.items, "downloading"))} />
      <StatCard
        label="В очереди на скачивание"
        value={formatInt(count(job.items, "download_queued"))}
      />
      <StatCard label="Блоки" value={<Chunks chunks={job.chunks} />} />
    </SimpleGrid>
  );
}
