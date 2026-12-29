import { useEffect, useRef } from "react";
import { SquarePen } from "lucide-react";
import type { Answer, Prompt } from "../../api/screening";
import { copy } from "./copy";
import { Review } from "./Review";
import { UrgentNotice } from "./UrgentNotice";
import type { Message } from "./useIntakeSession";

export function Transcript({
  prompt,
  messages,
  answer,
  busy,
  canSample,
  onSample,
}: {
  prompt: Prompt;
  messages: Message[];
  answer: Answer | null;
  busy: boolean;
  canSample: boolean;
  onSample: () => void;
}) {
  const { language } = prompt;
  const t = copy[language];
  const opening =
    !messages.length &&
    !answer &&
    !prompt.complete &&
    !prompt.urgent &&
    prompt.field !== "review";
  const log = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const chat = log.current;
    if (!chat || opening) return;
    function reveal(container: HTMLDivElement) {
      const latest = container.lastElementChild;
      if (latest && latest.clientHeight > container.clientHeight - 48) {
        container.scrollTop +=
          latest.getBoundingClientRect().top -
          container.getBoundingClientRect().top;
      } else {
        container.scrollTop = container.scrollHeight;
      }
    }
    reveal(chat);
    // A mobile keyboard or rotation can shrink the transcript after a reply.
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => reveal(chat));
    observer.observe(chat);
    return () => observer.disconnect();
  }, [prompt, answer, busy, opening]);

  return (
    <div
      className="transcript"
      ref={log}
      role="log"
      aria-label={t.conversation}
      aria-live="polite"
    >
      {messages.map((message, index) => (
        <Bubble key={index} {...message} />
      ))}
      {opening ? (
        <div className="opening">
          <img src="/brand.svg" alt="" width="54" height="54" />
          <h2>{prompt.text}</h2>
          <p>{prompt.interview ? t.aboutIntro : t.describe}</p>
          {!prompt.interview && (
            <button
              className="text-btn sample"
              disabled={!canSample}
              onClick={onSample}
            >
              <SquarePen size={17} /> {t.fill}
            </button>
          )}
        </div>
      ) : prompt.urgent ? (
        <UrgentNotice language={language} text={prompt.text} />
      ) : (
        <div className="current-turn">
          <Bubble language={language} user={false} text={prompt.text} />
          {prompt.limited && !prompt.complete && (
            <p className="limited-note">{t.limited}</p>
          )}
          <Review prompt={prompt} />
        </div>
      )}
      {answer && <Bubble language={language} user text={answer.text} />}
      {busy && (
        <span className="pending" role="status">
          {t.pending}
        </span>
      )}
    </div>
  );
}

function Bubble({ user, text, language }: Message) {
  return (
    <div lang={language} className={user ? "bubble user" : "bubble"}>
      <span className="sr-only">
        {user ? copy[language].you : "NeuroCare"}:{" "}
      </span>
      {!user && <img alt="" src="/brand.svg" width="34" height="34" />}
      <p>{text}</p>
    </div>
  );
}
