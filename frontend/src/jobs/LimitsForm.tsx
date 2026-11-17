import { Button, Group, SimpleGrid, Stack, Text, TextInput } from "@mantine/core";
import { useForm } from "@mantine/form";

import { useAuth } from "../auth/AuthContext";
import { Can } from "../auth/Can";
import { showSuccess } from "../api/notify";
import { buildLimitsPatch, limitsToValues, validateLimits } from "./limitsPatch";
import type { LimitValues } from "./limitsPatch";
import { usePatchJob } from "./queries";
import type { JobDetail } from "./queries";

/** Лимиты на ходу: RPS, потоки и стоп-условия. Видны всем, менять может оператор. */
export function LimitsForm({ job }: { job: JobDetail }) {
  const patch = usePatchJob(job.id);
  const { can } = useAuth(); // наблюдатель видит лимиты, но не меняет (сервер проверит роль сам)
  const form = useForm<LimitValues>({
    initialValues: limitsToValues(job.limits),
    validate: validateLimits,
  });

  const submit = (values: LimitValues) => {
    const body = buildLimitsPatch(job.limits, values);
    if (Object.keys(body).length === 0) {
      showSuccess("Ничего не изменилось");
      return;
    }
    patch.mutate({ limits: body });
  };

  const field = (key: keyof LimitValues, label: string, placeholder: string, mode: "numeric" | "decimal") => (
    <TextInput
      label={label}
      placeholder={placeholder}
      inputMode={mode}
      readOnly={!can("operator")}
      {...form.getInputProps(key)}
    />
  );

  return (
    <form onSubmit={form.onSubmit(submit)}>
      <Stack gap="sm">
        <Text fw={600}>Лимиты и стоп-условия</Text>
        <Text size="sm" c="dimmed">
          Пустое поле значит «без ограничения». Агенты получат новые значения со следующим heartbeat.
        </Text>
        <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }}>
          {field("rps", "Лимит запросов в секунду (RPS)", "без лимита", "decimal")}
          {field("threads", "Потоков на агента", "как у агента", "numeric")}
          {field("maxRuntimeMin", "Остановить через (минут)", "не ограничено", "decimal")}
          {field("maxIds", "Остановить после id", "не ограничено", "numeric")}
          {field("maxMissingInARow", "Остановить после N не найденных подряд", "не ограничено", "numeric")}
        </SimpleGrid>
        <Can min="operator">
          <Group>
            <Button type="submit" loading={patch.isPending}>
              Сохранить
            </Button>
            <Button variant="default" onClick={() => form.setValues(limitsToValues(job.limits))}>
              Сбросить
            </Button>
          </Group>
        </Can>
      </Stack>
    </form>
  );
}
