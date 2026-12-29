import { useEffect, useRef, useState } from "react";
import {
  Check,
  CircleAlert,
  LogOut,
  MessageSquareText,
  RotateCw,
  Volume2,
} from "lucide-react";
import type { Session, Language } from "../../api/screening";
import { Composer } from "./Composer";
import { Transcript } from "./Transcript";
import { UrgentNotice } from "./UrgentNotice";
import { useIntakeSession } from "./useIntakeSession";
import { Modal } from "../../components/Modal";
import { copy } from "./copy";
import { LanguagePicker } from "./LanguagePicker";
import { VoiceStatus } from "./speech/VoiceStatus";
import { Notifications } from "./Notifications";
import { Feedback } from "./Feedback";

interface Props {
  session: Session;
  helpOpen: boolean;
  onLanguage: (language: Language, urgent?: boolean) => void;
  onClear: (message?: string) => void;
}

function stage(field: string, language: Language) {
  const t = copy[language];
  switch (field) {
    case "name":
    case "age":
    case "gender":
      return t.about;
    case "history":
    case "medications":
    case "lifestyle":
      return t.history;
    case "review":
    case "edit":
      return t.review;
    default:
      return t.symptoms;
  }
}

export function Screening({ helpOpen, session, onClear, onLanguage }: Props) {
  const [modal, setModal] = useState<"end" | "feedback" | "withdraw" | null>(
    null,
  );
  const [rated, setRated] = useState(false);
  const input = useRef<HTMLTextAreaElement>(null);
  const {
    prompt,
    messages,
    draft,
    setDraft,
    answer,
    error,
    switching,
    busy,
    done,
    closing,
    speech,
    withdrawError,
    resetWithdrawError,
    end,
    withdraw,
    changeLanguage,
    send,
    retry,
  } = useIntakeSession(
    session,
    helpOpen || !!modal,
    onClear,
    (language, urgent) => {
      if (urgent) setModal(null);
      onLanguage(language, urgent);
    },
  );
  const { language } = prompt;
  const t = copy[language];
  const { token } = session;
  const dictating = !!speech.stage;

  useEffect(() => {
    if (!done && !answer) input.current?.focus({ preventScroll: true });
  }, [prompt, done, answer, error]);

  const title = prompt.urgent
    ? t.urgent
    : prompt.complete
      ? t.complete
      : prompt.interview && ["symptoms", "followup"].includes(prompt.field)
        ? t.story
        : stage(prompt.field, language);

  return (
    <main className="screening panel">
      <div className="screening-header">
        <h1>{title}</h1>
        <div className="flex gap-1 items-center">
          {!done && (
            <LanguagePicker
              language={language}
              onChange={changeLanguage}
              disabled={!!answer || switching || closing || dictating}
            />
          )}
          <button
            className="text-btn read-aloud"
            aria-label={t.readAloud}
            title={t.readAloud}
            aria-pressed={speech.reading}
            disabled={dictating || !!answer || switching || closing}
            onClick={speech.toggleSpeaker}
          >
            <Volume2 size={19} />
            <span className="hidden md:inline">{t.readAloud}</span>
          </button>
          {!prompt.urgent &&
            (rated ? (
              <span role="status" className="rated">
                <Check size={17} /> {t.thanks}
              </span>
            ) : (
              <button
                className="text-btn"
                aria-label={t.feedback}
                onClick={() => setModal("feedback")}
              >
                <MessageSquareText size={19} />
                <span className="hidden sm:inline">{t.feedback}</span>
              </button>
            ))}
          {!done && (
            <button
              className="text-btn exit"
              aria-label={t.end}
              onClick={() => {
                resetWithdrawError();
                setModal("end");
              }}
            >
              <LogOut size={18} />{" "}
              <span className="hidden sm:inline">{t.end}</span>
            </button>
          )}
        </div>
      </div>
      {speech.alert && <UrgentNotice {...speech.alert} voice />}
      <Transcript
        prompt={prompt}
        messages={messages}
        answer={answer}
        busy={busy}
        canSample={!switching && !dictating && !closing && !draft}
        onSample={() => {
          setDraft(t.sample);
          input.current?.focus();
        }}
      />
      <div className="chat-controls">
        <VoiceStatus
          language={language}
          stage={speech.stage}
          notice={speech.notice}
          onCancel={speech.interrupt}
        />
        {error && (
          <div role="alert" className="retry">
            <CircleAlert size={18} />
            <p>{error}</p>
            {retry && (
              <button className="text-btn ml-auto" onClick={retry}>
                <RotateCw size={17} /> {t.retry}
              </button>
            )}
          </div>
        )}
        {done && !prompt.urgent && (
          <Notifications token={token} language={language} />
        )}
        {done ? (
          <div className="flex flex-col gap-1 sm:flex-row-reverse sm:gap-4">
            <button className="primary flex-1" disabled={closing} onClick={end}>
              {t.finish}
            </button>
            <button
              className="text-btn"
              disabled={closing}
              onClick={() => {
                resetWithdrawError();
                setModal("withdraw");
              }}
            >
              {t.withdraw}
            </button>
          </div>
        ) : (
          <Composer
            input={input}
            prompt={prompt}
            draft={draft}
            answered={!!answer}
            disabled={switching || closing}
            stage={speech.stage}
            onChange={(text) => {
              speech.clearNotice();
              setDraft(text);
            }}
            onSend={send}
            onMic={dictating ? speech.finish : speech.dictate}
          />
        )}
      </div>
      {(modal === "end" || modal === "withdraw") && (
        <Modal
          closeLabel={t.close}
          title={modal === "end" ? t.endTitle : t.withdrawTitle}
          onClose={() => {
            if (!closing) setModal(null);
          }}
        >
          <p className="muted">
            {modal === "end" ? t.endBody : t.withdrawBody}
          </p>
          {withdrawError && (
            <p className="error mt-3" role="alert">
              {t.deleteFailed}
            </p>
          )}
          <div className="dialog-actions">
            <button
              className="secondary"
              disabled={closing}
              onClick={() => setModal(null)}
            >
              {modal === "end" ? t.keep : t.cancel}
            </button>
            <button className="primary" disabled={closing} onClick={withdraw}>
              {closing ? t.deleting : modal === "end" ? t.clear : t.delete}
            </button>
          </div>
        </Modal>
      )}
      {modal === "feedback" && (
        <Feedback
          language={language}
          token={token}
          onClose={() => setModal(null)}
          onSuccess={() => {
            setRated(true);
            setModal(null);
          }}
          onExpired={() => onClear(t.expired)}
        />
      )}
    </main>
  );
}
