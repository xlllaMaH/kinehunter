import { Badge, Text } from "@mantine/core";

import { useStream } from "./StreamContext";
import type { StreamStatus } from "./StreamContext";

const VIEW: Record<StreamStatus, { color: string; label: string }> = {
  connecting: { color: "gray", label: "подключение…" },
  live: { color: "green", label: "live" },
  stale: { color: "yellow", label: "данные устарели" },
  offline: { color: "red", label: "нет связи" },
};

/** Индикатор связи с потоком живых цифр для шапки. */
export function LiveBadge() {
  const { status } = useStream();
  const { color, label } = VIEW[status];
  // На узком экране остаётся цветная точка (название связи есть в подсказке и для скринридера)
  return (
    <Badge
      color={color}
      variant="dot"
      aria-label={`Связь: ${label}`}
      title={`Связь: ${label}`}
      data-status={status}
      px={6}
    >
      <Text span inherit visibleFrom="sm">
        {label}
      </Text>
    </Badge>
  );
}
