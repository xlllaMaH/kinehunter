import { AppShell, Burger, Group, NavLink, Text, Title } from "@mantine/core";
import { useDisclosure } from "@mantine/hooks";
import { NavLink as RouterLink, Route, Routes } from "react-router-dom";

import { NAV_ITEMS } from "./nav";
import { Placeholder } from "./pages/Placeholder";

export function App() {
  const [opened, { toggle, close }] = useDisclosure();

  return (
    <AppShell
      header={{ height: 56 }}
      navbar={{ width: 220, breakpoint: "sm", collapsed: { mobile: !opened } }}
      padding="md"
    >
      <AppShell.Header>
        <Group h="100%" px="md" justify="space-between">
          <Group>
            <Burger opened={opened} onClick={toggle} hiddenFrom="sm" size="sm" aria-label="Меню" />
            <Title order={4}>Поиск и скачивание видео</Title>
          </Group>
        </Group>
      </AppShell.Header>

      <AppShell.Navbar p="xs">
        {NAV_ITEMS.map((item) => (
          <NavLink
            key={item.path}
            component={RouterLink}
            to={item.path}
            label={item.label}
            onClick={close}
          />
        ))}
      </AppShell.Navbar>

      <AppShell.Main>
        <Routes>
          {NAV_ITEMS.map((item) => (
            <Route key={item.path} path={item.path} element={<Placeholder title={item.label} />} />
          ))}
          <Route path="*" element={<Text>Страница не найдена</Text>} />
        </Routes>
      </AppShell.Main>
    </AppShell>
  );
}
