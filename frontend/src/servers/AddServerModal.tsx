import {
  Alert,
  Button,
  Collapse,
  FileInput,
  Group,
  Modal,
  PasswordInput,
  SegmentedControl,
  SimpleGrid,
  Stack,
  Text,
  Textarea,
  TextInput,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import { useState } from "react";

import { errorMessage } from "../api/notify";
import { EMPTY_SERVER_FORM, buildServerBody, validateServer } from "./createBody";
import type { ServerFormValues } from "./createBody";
import { useCreateServer } from "./queries";

interface Props {
  opened: boolean;
  onClose: () => void;
  onCreated?: (id: number) => void;
}

/** Форма «Добавить сервер». Пароль и ключ уходят один раз на координатор и хранятся там
 * зашифрованными; браузер их не запоминает и обратно не получает. */
export function AddServerModal({ opened, onClose, onCreated }: Props) {
  const form = useForm<ServerFormValues>({
    initialValues: EMPTY_SERVER_FORM,
    validate: (values) => validateServer(values),
  });
  const create = useCreateServer();
  const [serverError, setServerError] = useState<string | null>(null);
  const [advanced, setAdvanced] = useState(false);

  const close = () => {
    form.reset(); // вместе со значениями уходит и введённый секрет
    setServerError(null);
    setAdvanced(false);
    onClose();
  };

  const submit = (values: ServerFormValues) => {
    setServerError(null);
    create.mutate(buildServerBody(values), {
      onSuccess: (server) => {
        close();
        onCreated?.(server.id);
      },
      onError: (error) => setServerError(errorMessage(error)),
    });
  };

  const readKeyFile = async (file: File | null) => {
    if (file) form.setFieldValue("privateKey", await file.text());
  };

  return (
    <Modal opened={opened} onClose={close} title="Добавить сервер" size="lg">
      <form onSubmit={form.onSubmit(submit)}>
        <Stack>
          {serverError && (
            <Alert color="red" role="alert">
              {serverError}
            </Alert>
          )}
          <TextInput
            label="Имя"
            description="Так агент будет называться в системе"
            placeholder="worker-04"
            data-autofocus
            {...form.getInputProps("name")}
          />
          <SimpleGrid cols={{ base: 1, sm: 3 }}>
            <TextInput
              label="Адрес"
              placeholder="203.0.113.10"
              style={{ gridColumn: "span 2" }}
              {...form.getInputProps("host")}
            />
            <TextInput label="Порт SSH" inputMode="numeric" {...form.getInputProps("port")} />
          </SimpleGrid>
          <SimpleGrid cols={{ base: 1, sm: 2 }}>
            <TextInput
              label="Пользователь"
              description="root или с беспарольным sudo"
              placeholder="deploy"
              {...form.getInputProps("sshUser")}
            />
            <TextInput label="Потоки агента" inputMode="numeric" {...form.getInputProps("threads")} />
          </SimpleGrid>

          <div>
            <Text size="sm" fw={500} mb={4}>
              Как войти
            </Text>
            <SegmentedControl
              fullWidth
              value={form.values.authType}
              onChange={(value) => form.setFieldValue("authType", value as ServerFormValues["authType"])}
              data={[
                { value: "key", label: "SSH-ключ" },
                { value: "password", label: "Пароль" },
              ]}
            />
          </div>
          {form.values.authType === "password" ? (
            <PasswordInput label="Пароль" autoComplete="off" {...form.getInputProps("password")} />
          ) : (
            <>
              <Textarea
                label="Закрытый ключ"
                description="Вставьте текст ключа или выберите файл"
                minRows={4}
                rows={4}
                spellCheck={false}
                autoComplete="off"
                styles={{ input: { fontFamily: "monospace", fontSize: 12 } }}
                {...form.getInputProps("privateKey")}
              />
              <FileInput
                label="или файл с ключом"
                placeholder="id_ed25519"
                onChange={(file) => void readKeyFile(file)}
                clearable
              />
              <PasswordInput
                label="Парольная фраза ключа (если есть)"
                autoComplete="off"
                {...form.getInputProps("passphrase")}
              />
            </>
          )}
          <Text size="xs" c="dimmed">
            Доступ шифруется на координаторе и больше не показывается. При первом подключении вы подтвердите отпечаток
            сервера.
          </Text>

          <Button
            variant="subtle"
            size="compact-sm"
            onClick={() => setAdvanced((v) => !v)}
            style={{ alignSelf: "flex-start" }}
          >
            {advanced ? "Скрыть настройки агента" : "Настройки агента (необязательно)"}
          </Button>
          <Collapse expanded={advanced}>
            <Stack>
              <TextInput
                label="Адрес сайта (TARGET_BASE_URL)"
                placeholder="https://kinescope.io"
                {...form.getInputProps("targetBaseUrl")}
              />
              <TextInput
                label="Разрешённые хосты (ALLOWED_TARGET_HOSTS)"
                placeholder="kinescope.io,*.kinescopecdn.net"
                {...form.getInputProps("allowedHosts")}
              />
              <SimpleGrid cols={{ base: 1, sm: 3 }}>
                <TextInput
                  label="Высота кадра, не выше"
                  placeholder="144"
                  inputMode="numeric"
                  {...form.getInputProps("maxHeight")}
                />
                <TextInput
                  label="Лимит места, МБ"
                  placeholder="51200"
                  inputMode="numeric"
                  {...form.getInputProps("storageLimitMb")}
                />
                <TextInput
                  label="Порог свободного, МБ"
                  placeholder="5000"
                  inputMode="numeric"
                  {...form.getInputProps("minFreeMb")}
                />
              </SimpleGrid>
            </Stack>
          </Collapse>

          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Отмена
            </Button>
            <Button type="submit" loading={create.isPending}>
              Добавить
            </Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
}
