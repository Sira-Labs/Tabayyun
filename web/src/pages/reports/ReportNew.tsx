import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { bodyOfForm, reportKeys, reportsApi, type ReportFormModel } from "../../reports";
import { ReportForm } from "./ReportForm";

/** `/reports/new`: create a report (workspace admins, spec 048); then its page. */
export function ReportNew() {
  const role = useWorkspaceRole();
  const navigate = useNavigate();
  const client = useQueryClient();
  const create = useMutation({
    mutationFn: (form: ReportFormModel) => reportsApi.create(bodyOfForm(form)),
    onSuccess: (report) => {
      void client.invalidateQueries({ queryKey: reportKeys.all });
      void navigate({ to: "/reports/$reportId", params: { reportId: report.id } });
    },
  });

  if (role !== null && !atLeast(role, "admin")) {
    return <p role="alert">Only workspace admins create reports.</p>;
  }
  return (
    <section aria-labelledby="new-report-heading" className="space-y-4">
      <h1 id="new-report-heading" className="text-lg font-semibold">
        New report
      </h1>
      <ReportForm submitLabel="Create report" pending={create.isPending} error={create.error} onSubmit={(form) => create.mutate(form)} />
    </section>
  );
}
