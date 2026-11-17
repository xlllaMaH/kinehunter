import { Alert, Button, Center, Loader, Stack } from "@mantine/core";

import { AuthProvider, useAuth } from "./auth/AuthContext";
import { Shell } from "./layout/Shell";
import { LoginPage } from "./pages/LoginPage";
import { StreamProvider } from "./stream/StreamContext";

// Пока сессии нет, видно только экран входа. Всё остальное открывается после проверки /api/auth/me.
function Gate() {
  const { state, reload } = useAuth();

  if (state.status === "loading") {
    return (
      <Center mih="100vh">
        <Loader aria-label="Загрузка" />
      </Center>
    );
  }
  if (state.status === "error") {
    return (
      <Center mih="100vh" p="md">
        <Stack align="center">
          <Alert color="red" role="alert">
            {state.message}
          </Alert>
          <Button onClick={reload}>Повторить</Button>
        </Stack>
      </Center>
    );
  }
  if (state.status === "anon") return <LoginPage />;
  // Одно общее соединение SSE на всё приложение; при выходе компонент размонтируется и поток закрывается
  return (
    <StreamProvider>
      <Shell />
    </StreamProvider>
  );
}

export function App() {
  return (
    <AuthProvider>
      <Gate />
    </AuthProvider>
  );
}
