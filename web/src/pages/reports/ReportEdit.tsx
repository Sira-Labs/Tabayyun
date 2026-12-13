import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { useState } from "react";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { reportKeys, reportPatch, reportsApi, type Report, type ReportBody, type ReportFormModel } from "../../reports";
import { ErrorLine } from "../admin/ui";
import { ReportForm } from "./ReportForm";

/** `/reports/:id/edit`: change a report (workspace admins, spec 048). Only what changed is sent. */
export function ReportEdit() {
  const { reportId } = useParams({ from: "/_app/reports/$reportId/edit" });
  // Keyed by report: the snapshot below belongs to one report and must not outlive a change
  // of the route's id.
  return <ReportEditBody key={reportId} reportId={reportId} />;
}

function ReportEditBody({ reportId }: { reportId: string }) {
  const role = useWorkspaceRole();
  const navigate = useNavigate();
  const client = useQueryClient();
  const report = useQuery({
    queryKey: reportKeys.detail(reportId),
    queryFn: () => reportsApi.get(reportId),
    refetchOnWindowFocus: false,
  });
  // The form and the patch use one snapshot of the report, taken once any refetch of a cached
  // copy has settled: a later refetch must not move the comparison under the form.
  const [snapshot, setSnapshot] = useState<Report | null>(null);
  if (snapshot === null && report.data && !report.isFetching) setSnapshot(report.data);
  const back = () => void navigate({ to: "/reports/$reportId", params: { reportId } });
  const save = useMutation({
    mutationFn: (patch: Partial<ReportBody>) => reportsApi.update(reportId, patch),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: reportKeys.all });
      back();
    },
  });

  if (role !== null && !atLeast(role, "admin")) {
    return <p role="alert">Only workspace admins change reports.</p>;
  }
  const submit = (form: ReportFormModel) => {
    if (!snapshot) return;
    const patch = reportPatch(snapshot, form);
    if (Object.keys(patch).length === 0) back();
    else save.mutate(patch);
  };
  return (
    <section aria-labelledby="edit-report-heading" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="edit-report-heading" className="text-lg font-semibold">
          Edit report{snapshot ? `: ${snapshot.name}` : ""}
        </h1>
        <Link to="/reports/$reportId" params={{ reportId }} className="text-sm underline">
          Back to the report
        </Link>
      </div>
      {!snapshot && !report.isError && <p>Loading report…</p>}
      <ErrorLine error={report.error} prefix="Could not load the report" />
      {snapshot && (
        <ReportForm report={snapshot} submitLabel="Save report" pending={save.isPending} error={save.error} onSubmit={submit} />
      )}
    </section>
  );
}
