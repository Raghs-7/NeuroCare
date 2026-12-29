import type { Report as ApiReport, ReportSummary } from "../../api/contracts";
import type { Client } from "../../api/transport";

export type { Observation } from "../../api/contracts";
export type Summary = Required<ReportSummary>;
export type Report = Summary & ApiReport;

export function reports(load: Client) {
  const route = (id: string) => "reports/" + encodeURIComponent(id);
  return {
    async list(signal: AbortSignal): Promise<Summary[]> {
      return (await load("reports", { signal })).json();
    },
    async get(id: string, signal: AbortSignal): Promise<Report> {
      return (await load(route(id), { signal })).json();
    },
    async review(id: string, signal: AbortSignal): Promise<Report> {
      return (
        await load(route(id) + "/review", { method: "POST", signal })
      ).json();
    },
    async pdf(id: string, signal: AbortSignal) {
      const response = await load(route(id) + "/pdf", { signal });
      if (
        !response.headers.get("content-type")?.startsWith("application/pdf")
      ) {
        throw new Error("Could not download the report.");
      }
      return response.blob();
    },
  };
}

export type Reports = ReturnType<typeof reports>;
