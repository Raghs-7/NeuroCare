import { useEffect, useReducer, useRef, useState } from "react";
import {
  ApiError,
  screening,
  type Answer,
  type Language,
  type Prompt,
  type Session,
} from "../../api/screening";
import { copy } from "./copy";
import { useSpeech } from "./speech/useSpeech";

export interface Message {
  user: boolean;
  language: Language;
  text: string;
}

type Pending =
  | { status: "sending"; answer: Answer }
  | { status: "switching"; language: Language };

type State = {
  prompt: Prompt;
  messages: Message[];
  draft: string;
  request:
    | Pending
    | { status: "idle" | "ended" }
    | { status: "retryable"; answer: Answer };
  error?: "invalid" | "failed" | "switchFailed";
};

type Action =
  | { type: "edit"; draft: string }
  | { type: "start"; request: Pending }
  | { type: "received"; prompt: Prompt }
  | { type: "failed"; invalid: boolean };

function settled(prompt: Prompt): State["request"] {
  return { status: prompt.urgent || prompt.complete ? "ended" : "idle" };
}

function reduce(state: State, action: Action): State {
  const { request, prompt, messages } = state;
  switch (action.type) {
    case "edit":
      return { ...state, draft: action.draft };
    case "start":
      return {
        ...state,
        draft: action.request.status === "sending" ? "" : state.draft,
        request: action.request,
        error: undefined,
      };
    case "received":
      return {
        ...state,
        request: settled(action.prompt),
        prompt: action.prompt,
        // A language switch only replaces the outstanding question.
        messages:
          request.status === "sending"
            ? [
                ...messages,
                { user: false, text: prompt.text, language: prompt.language },
                {
                  user: true,
                  text: request.answer.text,
                  language: action.prompt.language,
                },
              ]
            : messages,
      };
    case "failed":
      if (request.status === "switching")
        return { ...state, request: { status: "idle" }, error: "switchFailed" };
      if (request.status !== "sending") return state;
      return action.invalid
        ? {
            ...state,
            request: { status: "idle" },
            draft: request.answer.text,
            error: "invalid",
          }
        : {
            ...state,
            request: { status: "retryable", answer: request.answer },
            error: "failed",
          };
  }
}

export function useIntakeSession(
  session: Session,
  paused: boolean,
  onClear: (message?: string) => void,
  onLanguage: (language: Language, urgent?: boolean) => void,
) {
  const [state, dispatch] = useReducer(reduce, {
    prompt: session.prompt,
    messages: [],
    draft: "",
    request: settled(session.prompt),
  });
  const { prompt, request, messages, draft } = state;
  const { token, session_ttl_seconds } = session;
  const t = copy[prompt.language];
  const expired = t.expired;
  const pending = useRef<AbortController | null>(null);
  const [closing, setClosing] = useState(false);
  const [withdrawError, setWithdrawError] = useState(false);
  const answer = "answer" in request ? request.answer : null;
  const switching = request.status === "switching";
  const done = request.status === "ended";
  const setDraft = (draft: string) => dispatch({ type: "edit", draft });
  const speech = useSpeech(
    token,
    prompt,
    onClear,
    paused || closing || !!answer || switching,
    setDraft,
  );

  useEffect(() => () => pending.current?.abort(), [token]);

  useEffect(() => {
    const idleLimit = (session_ttl_seconds ?? 900) * 1000;
    const expiresAt = Date.now() + idleLimit;
    const clear = () => {
      pending.current?.abort();
      void screening.end(token).catch(() => {});
      onClear(expired);
    };
    const checkExpiry = () => {
      if (Date.now() >= expiresAt) clear();
    };
    const timeout = window.setTimeout(clear, idleLimit);
    window.addEventListener("pagehide", clear);
    document.addEventListener("visibilitychange", checkExpiry);
    return () => {
      window.clearTimeout(timeout);
      window.removeEventListener("pagehide", clear);
      document.removeEventListener("visibilitychange", checkExpiry);
    };
  }, [token, session_ttl_seconds, onClear, prompt, expired]);

  async function end() {
    setClosing(true);
    try {
      await screening.end(token);
      onClear();
    } catch (e) {
      onClear(e instanceof ApiError && e.status === 401 ? "" : t.unconfirmed);
    }
  }

  async function withdraw() {
    if (closing) return;
    setClosing(true);
    setWithdrawError(false);
    try {
      await screening.withdraw(token);
      pending.current?.abort();
      onClear(t.withdrawn);
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 401) {
        onClear(t.withdrawalExpired);
      } else {
        setWithdrawError(true);
        setClosing(false);
      }
    }
  }

  async function run(action: Pending) {
    if (pending.current || done || closing || speech.stage) return;
    const controller = new AbortController();
    pending.current = controller;
    const { signal } = controller;
    speech.clearNotice();
    dispatch({ type: "start", request: action });
    try {
      const next =
        action.status === "switching"
          ? await screening.changeLanguage(token, action.language, signal)
          : await screening.respond(token, action.answer, signal);
      if (signal.aborted) return;
      if (action.status === "sending") speech.clearAlert();
      dispatch({ type: "received", prompt: next });
      onLanguage(next.language, next.urgent);
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.status === 401)
        return onClear(expired);
      dispatch({
        type: "failed",
        invalid: error instanceof ApiError && error.status === 422,
      });
    } finally {
      pending.current = null;
    }
  }

  function send(text: string) {
    if (!text.trim() || request.status !== "idle") return;
    void run({
      status: "sending",
      answer: { text: text.trim(), turn_id: crypto.randomUUID() },
    });
  }

  function changeLanguage(language: Language) {
    if (language !== prompt.language && request.status === "idle")
      void run({ status: "switching", language });
  }

  return {
    prompt,
    messages,
    draft,
    setDraft,
    answer,
    switching,
    closing,
    speech,
    done,
    busy: request.status === "sending",
    error: state.error && t[state.error],
    retry:
      request.status === "retryable"
        ? () => run({ status: "sending", answer: request.answer })
        : undefined,
    withdrawError,
    resetWithdrawError: () => setWithdrawError(false),
    changeLanguage,
    send,
    end,
    withdraw,
  };
}
