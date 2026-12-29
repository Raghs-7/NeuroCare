import type { Draft } from "./contracts";
import { patientClient } from "./screening";

export async function transcribe(
  token: string,
  signal: AbortSignal,
  wav: ArrayBuffer,
): Promise<Draft> {
  return (
    await patientClient(token)("speech/transcribe", {
      method: "POST",
      signal,
      timeoutMs: 60_000,
      body: wav,
    })
  ).json();
}

export async function synthesize(token: string, signal: AbortSignal) {
  const response = await patientClient(token)("speech/synthesize", {
    method: "POST",
    signal,
    timeoutMs: 60_000,
  });
  if (!response.headers.get("content-type")?.startsWith("audio/wav"))
    throw new Error("Unexpected audio format");
  return response.arrayBuffer();
}
