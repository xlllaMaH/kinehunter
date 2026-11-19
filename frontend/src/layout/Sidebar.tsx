import {
  Badge,
  Box,
  Divider,
  Group,
  NavLink,
  Stack,
  Text,
  Tooltip,
} from "@mantine/core";
import { useLocation, Link } from "react-router-dom";
import type { ReactNode } from "react";

import { useAuth } from "../auth/AuthContext";
import { NAV_GROUPS, isActivePath } from "../nav";
import type { NavItem } from "../nav";
import { useStream } from "../stream/StreamContext";
import { ChevronIcon, NavIcon } from "./icons";
import { StorageMeter } from "./StorageMeter";

const WORKER_DOT: Record<string, { color: string; label: string }> = {
  online: { color: "var(--mantine-color-green-6)", label: "онлайн" },
  offline: { color: "var(--mantine-color-red-6)", label: "нет связи" },
  disabled: { color: "var(--mantine-color-gray-5)", label: "отключён" },
};

/** Живые индикаторы у пунктов меню. Берутся из снимка SSE, ничего не считаются на фронте;
 * пока данные не свежие, не показываются (чтобы не врать устаревшими цифрами). */
function useIndicators(): Record<string, ReactNode> {
  const { status, snapshot } = useStream();
  if (status !== "live" || !snapshot) return {};
  const indicators: Record<string, ReactNode> = {};
  const running = snapshot.totals.jobs_running;
  if (running > 0) {
    indicators["/jobs"] = (
      <Badge
        size="sm"
        circle
        aria-label={`Идёт заданий: ${running}`}
        title={`Идёт заданий: ${running}`}
      >
        {running}
      </Badge>
    );
  }
  if (snapshot.workers.length > 0) {
    const online = snapshot.workers.filter((w) => w.status === "online").length;
    const summary = `Агентов онлайн: ${online} из ${snapshot.workers.length}`;
    indicators["/workers"] = (
      <Group
        gap={4}
        wrap="nowrap"
        role="img"
        aria-label={summary}
        title={summary}
      >
        {snapshot.workers.map((w) => {
          const dot = WORKER_DOT[w.status] ?? WORKER_DOT["offline"]!;
          return (
            <Box
              key={w.id}
              data-worker-status={w.status}
              title={`${w.name}: ${dot.label}`}
              style={{
                width: 8,
                height: 8,
                borderRadius: "50%",
                background: dot.color,
              }}
            />
          );
        })}
      </Group>
    );
  }
  return indicators;
}

interface Props {
  /** Узкая панель из одних значков (только на компьютере). */
  rail: boolean;
  onNavigate: () => void;
  onToggleRail: () => void;
}

export function Sidebar({ rail, onNavigate, onToggleRail }: Props) {
  const { can } = useAuth();
  const { pathname } = useLocation();
  const indicators = useIndicators();

  const link = (item: NavItem) => {
    const active = isActivePath(item.path, pathname);
    const node = (
      <NavLink
        key={item.path}
        component={Link}
        to={item.path}
        label={rail ? undefined : item.label}
        aria-label={item.label}
        leftSection={<NavIcon name={item.icon} />}
        rightSection={rail ? undefined : indicators[item.path]}
        active={active}
        variant="light"
        onClick={onNavigate}
        // полоска слева у текущего пункта: видна и без цвета, поэтому не зависит от темы
        styles={{
          root: {
            borderRadius: "var(--mantine-radius-md)",
            boxShadow: active
              ? "inset 3px 0 0 var(--mantine-primary-color-filled)"
              : undefined,
            justifyContent: rail ? "center" : undefined,
          },
          label: {
            fontWeight: active ? 600 : 400,
            fontSize: "var(--mantine-font-size-sm)",
          },
          section: rail ? { marginInlineEnd: 0 } : undefined,
        }}
      />
    );
    return rail ? (
      <Tooltip key={item.path} label={item.label} position="right" withArrow>
        {node}
      </Tooltip>
    ) : (
      node
    );
  };

  const groups = NAV_GROUPS.map((group) => ({
    ...group,
    items: group.items.filter((item) => !item.adminOnly || can("admin")),
  })).filter((group) => group.items.length > 0);

  return (
    <Stack h="100%" justify="space-between" gap="md">
      <Stack gap="md">
        {groups.map((group, index) => (
          <Stack key={group.label} gap={2}>
            {rail ? (
              index > 0 && <Divider my={4} />
            ) : (
              <Text size="xs" c="dimmed" px="sm" pb={2}>
                {group.label}
              </Text>
            )}
            {group.items.map(link)}
          </Stack>
        ))}
      </Stack>

      <Stack gap="xs">
        <StorageMeter rail={rail} />
        {/* Сворачивание нужно только на компьютере: на телефоне панель и так выезжает по кнопке */}
        <Box visibleFrom="sm">
          <Tooltip
            label={rail ? "Развернуть меню" : "Свернуть меню"}
            position="right"
            withArrow
            disabled={!rail}
          >
            <NavLink
              component="button"
              type="button"
              label={rail ? undefined : "Свернуть"}
              aria-label={rail ? "Развернуть меню" : "Свернуть меню"}
              aria-expanded={!rail}
              leftSection={<ChevronIcon direction={rail ? "right" : "left"} />}
              onClick={onToggleRail}
              c="dimmed"
              styles={{
                root: {
                  borderRadius: "var(--mantine-radius-md)",
                  justifyContent: rail ? "center" : undefined,
                },
                section: rail ? { marginInlineEnd: 0 } : undefined,
                label: { fontSize: "var(--mantine-font-size-sm)" },
              }}
            />
          </Tooltip>
        </Box>
      </Stack>
    </Stack>
  );
}
