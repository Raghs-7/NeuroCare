import type {
  Consent,
  Feedback,
  Language as LanguageRequest,
  Response as ServerPrompt,
  SessionCreated,
  Turn,
} from "./contracts";
import { request, scopedClient } from "./transport";
export { RequestError as ApiError } from "./transport";

export const languageNames = { en: "English", hi: "हिंदी" };
export type Language = keyof typeof languageNames;

// FastAPI includes these defaults in every serialized prompt.
export type Prompt = ServerPrompt &
  Required<Pick<ServerPrompt, "choices" | "complete" | "urgent">> & {
    language: Language;
  };
export type Session = SessionCreated & { prompt: Prompt };
export type Answer = Turn;

export function patientClient(token: string, onExpired?: () => void) {
  return scopedClient(
    token,
    [
      "sessions",
      "language",
      "turns",
      "consent",
      "feedback",
      "speech",
      "appointments",
      "notifications",
    ],
    onExpired,
  );
}

export const screening = {
  async start(language: Language, hostedConsent = false): Promise<Session> {
    const consent: Consent = {
      consent: true,
      language,
      interview: true,
      ...(hostedConsent && { hosted_consent: true }),
    };
    return (
      await request("sessions", {
        method: "POST",
        body: JSON.stringify(consent),
      })
    ).json();
  },
  // A local model may need to load into memory on the first turn.
  async changeLanguage(
    token: string,
    language: Language,
    signal: AbortSignal,
  ): Promise<Prompt> {
    return (
      await patientClient(token)("language", {
        method: "POST",
        body: JSON.stringify({ language } satisfies LanguageRequest),
        timeoutMs: 55_000,
        signal,
      })
    ).json();
  },
  async respond(
    token: string,
    answer: Answer,
    signal: AbortSignal,
  ): Promise<Prompt> {
    return (
      await patientClient(token)("turns", {
        method: "POST",
        body: JSON.stringify(answer),
        timeoutMs: 55_000,
        signal,
      })
    ).json();
  },
  giveFeedback: (token: string, rating: number, comment: string) =>
    patientClient(token)("feedback", {
      method: "POST",
      body: JSON.stringify({ rating, comment } satisfies Feedback),
    }),
  end: (token: string) =>
    patientClient(token)("sessions", {
      method: "DELETE",
      timeoutMs: 5_000,
      keepalive: true,
    }),
  withdraw: (token: string) =>
    patientClient(token)("consent", {
      method: "DELETE",
      timeoutMs: 5_000,
      keepalive: true,
    }),
};
