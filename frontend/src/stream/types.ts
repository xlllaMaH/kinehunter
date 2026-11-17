// Форма снимка, который агрегатор координатора шлёт по SSE (coordinator/services/aggregate.py).
// В OpenAPI потока нет, поэтому типы описаны здесь. Все цифры уже посчитаны сервером.

export interface ResourceSnapshot {
  cpu_percent?: number | null;
  load_avg?: [number, number, number] | null;
  memory_used?: number | null;
  memory_total?: number | null;
  swap_used?: number | null;
  swap_total?: number | null;
  disk_used?: number | null;
  disk_total?: number | null;
  disk_free?: number | null;
  net_bytes_sent?: number | null;
  net_bytes_recv?: number | null;
}

export interface LiveJob {
  id: number;
  name: string;
  status: string;
  ids_total: number | null;
  ids_processed: number;
  percent: number | null;
  ids_per_s: number;
  eta_s: number | null;
  found: number;
  /** items по статусам: found, not_found, forbidden, completed, failed ... */
  items: Record<string, number>;
  /** блоки по статусам: pending, leased, done, failed */
  chunks: Record<string, number>;
  files: number;
  bytes: number;
  bytes_per_s: number;
}

/** Блок id, который агент сейчас проверяет; проценты и счётчики посчитал сервер. */
export interface LiveWorkChunk {
  start: number;
  end: number;
  ids_done: number;
  ids_total: number;
}

/** Чем агент занят по одному заданию: блоки в работе и скачиваемые видео. */
export interface LiveWork {
  job_id: number;
  job_name: string;
  chunks: LiveWorkChunk[];
  downloads: number;
  bytes_done: number;
}

export interface LiveWorker {
  id: number;
  name: string;
  status: string;
  threads: number;
  last_heartbeat: string | null;
  disk_free: number | null;
  resources: ResourceSnapshot | null;
  downloads: number;
  leased_chunks: number;
  /** Где агент работает; у свободного агента пусто. Поля может не быть у старого сервера. */
  work?: LiveWork[];
}

export interface Snapshot {
  ts: number;
  jobs: LiveJob[];
  workers: LiveWorker[];
  totals: {
    ids_per_s: number;
    bytes_per_s: number;
    workers_online: number;
    jobs_running: number;
  };
}

/** Разбирает тело SSE-сообщения; если форма не та, возвращает null (сообщение игнорируется). */
export function parseSnapshot(raw: string): Snapshot | null {
  try {
    const value: unknown = JSON.parse(raw);
    if (typeof value !== "object" || value === null) return null;
    const s = value as Partial<Snapshot>;
    if (!Array.isArray(s.jobs) || !Array.isArray(s.workers)) return null;
    if (typeof s.totals !== "object" || s.totals === null) return null;
    if (typeof s.ts !== "number") return null;
    return s as Snapshot;
  } catch {
    return null;
  }
}
