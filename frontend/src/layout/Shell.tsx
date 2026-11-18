import {
  ActionIcon,
  AppShell,
  Badge,
  Burger,
  Button,
  Group,
  Text,
  Title,
  useMantineColorScheme,
} from "@mantine/core";
import { useDisclosure, useMediaQuery } from "@mantine/hooks";
import { Route, Routes } from "react-router-dom";

import { useAuth } from "../auth/AuthContext";
import { ROLE_LABELS } from "../auth/roles";
import { AuditPage } from "../pages/AuditPage";
import { DashboardPage } from "../pages/DashboardPage";
import { DownloadsPage } from "../pages/DownloadsPage";
import { EventsPage } from "../pages/EventsPage";
import { JobDetailPage } from "../pages/JobDetailPage";
import { JobsPage } from "../pages/JobsPage";
import { ResultsPage } from "../pages/ResultsPage";
import { ServersPage } from "../pages/ServersPage";
import { TerminalPage } from "../pages/TerminalPage";
import { WorkersPage } from "../pages/WorkersPage";
import { LiveBadge } from "../stream/LiveBadge";
import { Sidebar } from "./Sidebar";
import { useRail } from "./useRail";

const SCHEMES = ["auto", "light", "dark"] as const;
const SCHEME_ICON = { auto: "◐", light: "☀", dark: "☾" } as const;
const SCHEME_NAME = { auto: "как в системе", light: "светлая", dark: "тёмная" } as const;

function ColorSchemeToggle() {
  const { colorScheme, setColorScheme } = useMantineColorScheme();
  const next = SCHEMES[(SCHEMES.indexOf(colorScheme) + 1) % SCHEMES.length] ?? "auto";
  return (
    <ActionIcon
      variant="subtle"
      size="lg"
      onClick={() => setColorScheme(next)}
      aria-label={`Тема: ${SCHEME_NAME[colorScheme]}. Переключить`}
      title={`Тема: ${SCHEME_NAME[colorScheme]}`}
    >
      {SCHEME_ICON[colorScheme]}
    </ActionIcon>
  );
}

export function Shell() {
  const [opened, { toggle, close }] = useDisclosure();
  const { user, role, logout } = useAuth();
  const [collapsed, toggleRail] = useRail();
  // Узкая панель только на компьютере; на телефоне меню выезжает целиком
  const desktop = useMediaQuery("(min-width: 48em)") ?? false;
  const rail = collapsed && desktop;

  return (
    <AppShell
      header={{ height: 56 }}
      navbar={{ width: rail ? 68 : 240, breakpoint: "sm", collapsed: { mobile: !opened } }}
      padding="md"
    >
      <AppShell.Header>
        <Group h="100%" px="md" justify="space-between" wrap="nowrap">
          <Group wrap="nowrap">
            <Burger opened={opened} onClick={toggle} hiddenFrom="sm" size="sm" aria-label="Меню" />
            <Title order={4} lineClamp={1} visibleFrom="sm">
              Поиск и скачивание видео
            </Title>
            {/* на телефоне длинное название не помещается рядом с кнопками */}
            <Title order={4} hiddenFrom="sm">
              Видео
            </Title>
          </Group>
          <Group gap="xs" wrap="nowrap" style={{ flexShrink: 0 }}>
            <LiveBadge />
            <ColorSchemeToggle />
            <Text size="sm" visibleFrom="xs">
              {user?.username}
            </Text>
            {role && (
              <Badge variant="light" visibleFrom="xs">
                {ROLE_LABELS[role]}
              </Badge>
            )}
            <Button variant="default" size="xs" onClick={() => void logout()}>
              Выйти
            </Button>
          </Group>
        </Group>
      </AppShell.Header>

      <AppShell.Navbar p="xs" aria-label="Разделы">
        <Sidebar rail={rail} onNavigate={close} onToggleRail={toggleRail} />
      </AppShell.Navbar>

      <AppShell.Main>
        <Routes>
          <Route path="/" element={<DashboardPage />} />
          <Route path="/workers" element={<WorkersPage />} />
          <Route path="/downloads" element={<DownloadsPage />} />
          <Route path="/servers" element={<ServersPage />} />
          <Route path="/terminal" element={<TerminalPage />} />
          <Route path="/results" element={<ResultsPage />} />
          <Route path="/events" element={<EventsPage />} />
          <Route path="/audit" element={<AuditPage />} />
          <Route path="/jobs" element={<JobsPage />} />
          <Route path="/jobs/:id" element={<JobDetailPage />} />
          <Route path="*" element={<Text>Страница не найдена</Text>} />
        </Routes>
      </AppShell.Main>
    </AppShell>
  );
}
