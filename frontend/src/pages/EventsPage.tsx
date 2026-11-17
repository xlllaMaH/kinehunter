import { JobScope } from "../components/JobScope";
import { EventsView } from "../logs/EventsView";

export function EventsPage() {
  return (
    <JobScope title="События" emptyText="Заданий пока нет, событий тоже.">
      {(job) => <EventsView jobId={job.id} />}
    </JobScope>
  );
}
