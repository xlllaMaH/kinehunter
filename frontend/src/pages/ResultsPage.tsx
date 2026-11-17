import { JobScope } from "../components/JobScope";
import { ResultsView } from "../results/ResultsView";

export function ResultsPage() {
  return (
    <JobScope title="Результаты" emptyText="Заданий пока нет, результатов тоже.">
      {(job) => <ResultsView jobId={job.id} jobStatus={job.status} />}
    </JobScope>
  );
}
