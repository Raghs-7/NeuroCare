import { expect, test, vi } from "vitest";
import { patientClient } from "../src/api/screening";
import { teamClient } from "../src/api/team";
import { RequestError } from "../src/api/transport";

test("clients refuse requests outside their credential scope before contacting the API", async () => {
  const fetch = vi.fn<typeof window.fetch>();
  vi.stubGlobal("fetch", fetch);
  const access = { access_token: "operator", expires_in: 300 };
  const patient = patientClient("visitor");
  const doctor = teamClient({ ...access, role: "doctor" }, vi.fn());
  const staff = teamClient({ ...access, role: "staff" }, vi.fn());
  await expect(patient("reports")).rejects.toThrow("scope");
  await expect(patient("appointments/../operations/usage")).rejects.toThrow(
    "scope",
  );
  await expect(doctor("appointments")).rejects.toThrow("scope");
  await expect(doctor("operations/usage")).rejects.toThrow("scope");
  await expect(staff("reports/one/pdf")).rejects.toThrow("scope");
  expect(fetch).not.toHaveBeenCalled();
});

test("an aborted request cannot expire a session and errors omit the response detail", async () => {
  const fetch = vi
    .fn<typeof window.fetch>()
    .mockImplementation(
      async () => new Response("private test detail", { status: 401 }),
    );
  vi.stubGlobal("fetch", fetch);
  const expired = vi.fn();
  const client = patientClient("visitor", expired);
  const controller = new AbortController();
  const stale = client("appointments", { signal: controller.signal });
  controller.abort();
  await expect(stale).rejects.toBeInstanceOf(RequestError);
  expect(fetch.mock.calls[0]?.[1]?.signal?.aborted).toBe(true);
  expect(expired).not.toHaveBeenCalled();
  await expect(client("appointments")).rejects.toMatchObject({
    status: 401,
    message: "Unable to complete request.",
  });
  expect(expired).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenLastCalledWith(
    "/api/v1/appointments",
    expect.objectContaining({
      cache: "no-store",
      redirect: "error",
      headers: { Authorization: "Bearer visitor" },
    }),
  );
});
