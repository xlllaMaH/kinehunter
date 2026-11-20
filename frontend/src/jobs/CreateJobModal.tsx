import {
  Alert,
  Button,
  Checkbox,
  Divider,
  Group,
  Modal,
  SimpleGrid,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import { useForm } from "@mantine/form";
import { useState } from "react";

import { errorMessage } from "../api/notify";
import { useWorkers } from "../workers/queries";
import { EMPTY_FORM, buildCreateBody, validateCreate } from "./createBody";
import type { CreateFormValues } from "./createBody";
import { useCreateJob } from "./queries";

interface Props {
  opened: boolean;
  onClose: () => void;
  onCreated?: (id: number) => void;
}

/** Форма «Новое задание». Проверка на странице мягкая, настоящие правила на сервере. */
export function CreateJobModal({ opened, onClose, onCreated }: Props) {
  const form = useForm<CreateFormValues>({
    initialValues: EMPTY_FORM,
    validate: (values) => validateCreate(values),
  });
  const create = useCreateJob();
  const workers = useWorkers();
  const [serverError, setServerError] = useState<string | null>(null);

  const close = () => {
    form.reset();
    setServerError(null);
    onClose();
  };

  const submit = (values: CreateFormValues) => {
    setServerError(null);
    create.mutate(buildCreateBody(values), {
      onSuccess: (job) => {
        close();
        onCreated?.(job.id);
      },
      onError: (error) => setServerError(errorMessage(error)),
    });
  };

  const toggleWorker = (id: number, on: boolean) => {
    const next = { ...form.values.workers };
    if (on) next[id] = "";
    else delete next[id];
    form.setFieldValue("workers", next);
  };

  return (
    <Modal opened={opened} onClose={close} title="Новое задание" size="lg">
      <form onSubmit={form.onSubmit(submit)}>
        <Stack>
          {serverError && (
            <Alert color="red" role="alert">
              {serverError}
            </Alert>
          )}
          <TextInput label="Название" data-autofocus {...form.getInputProps("name")} />

          <SimpleGrid cols={{ base: 1, sm: 2 }}>
            <TextInput label="Диапазон: с id" inputMode="numeric" {...form.getInputProps("rangeStart")} />
            <TextInput
              label="по id"
              inputMode="numeric"
              disabled={form.values.endless}
              {...form.getInputProps("rangeEnd")}
            />
          </SimpleGrid>
          <Checkbox
            label="Без конца (идти вперёд, пока не остановят)"
            {...form.getInputProps("endless", { type: "checkbox" })}
          />
          <TextInput
            label="Размер блока (сколько id в одном блоке)"
            inputMode="numeric"
            {...form.getInputProps("chunkSize")}
          />

          <Divider label="Агенты" labelPosition="left" />
          <Text size="sm" c="dimmed">
            Если никого не выбрать, блоки берут все агенты. Потоки можно задать для этого задания.
          </Text>
          {workers.isLoading && <Text size="sm">Загрузка агентов…</Text>}
          {workers.data?.map((w) => {
            const checked = w.id in form.values.workers;
            return (
              <Group key={w.id} justify="space-between" wrap="nowrap">
                <Checkbox
                  label={`${w.name} (потоков по умолчанию: ${w.threads})`}
                  checked={checked}
                  onChange={(e) => toggleWorker(w.id, e.currentTarget.checked)}
                />
                {checked && (
                  <TextInput
                    aria-label={`Потоки ${w.name}`}
                    placeholder="потоки"
                    inputMode="numeric"
                    w={100}
                    value={form.values.workers[w.id] ?? ""}
                    error={form.errors[`worker-${w.id}`]}
                    onChange={(e) =>
                      form.setFieldValue("workers", {
                        ...form.values.workers,
                        [w.id]: e.currentTarget.value,
                      })
                    }
                  />
                )}
              </Group>
            );
          })}

          <Divider label="Лимиты" labelPosition="left" />
          <SimpleGrid cols={{ base: 1, sm: 2 }}>
            <TextInput
              label="Лимит запросов в секунду (RPS)"
              placeholder="без лимита"
              inputMode="decimal"
              {...form.getInputProps("rps")}
            />
            <TextInput
              label="Потоков на агента"
              placeholder="как у агента"
              inputMode="numeric"
              {...form.getInputProps("threads")}
            />
          </SimpleGrid>

          <Divider label="Остановить само, когда" labelPosition="left" />
          <SimpleGrid cols={{ base: 1, sm: 3 }}>
            <TextInput
              label="Прошло минут"
              placeholder="не ограничено"
              inputMode="decimal"
              {...form.getInputProps("maxRuntimeMin")}
            />
            <TextInput
              label="Проверено id"
              placeholder="не ограничено"
              inputMode="numeric"
              {...form.getInputProps("maxIds")}
            />
            <TextInput
              label="Не найдено подряд"
              placeholder="не ограничено"
              inputMode="numeric"
              {...form.getInputProps("maxMissingInARow")}
            />
          </SimpleGrid>

          <Checkbox
            label="Запустить сразу после создания"
            {...form.getInputProps("autostart", { type: "checkbox" })}
          />

          <Group justify="flex-end">
            <Button variant="default" onClick={close}>
              Отмена
            </Button>
            <Button type="submit" loading={create.isPending}>
              Создать
            </Button>
          </Group>
        </Stack>
      </form>
    </Modal>
  );
}
