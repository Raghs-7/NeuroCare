import type { Ref } from "react";
import { Mic, SendHorizontal, Square } from "lucide-react";
import type { Prompt } from "../../api/screening";
import { copy } from "./copy";
import type { Stage } from "./speech/useSpeech";

export function Composer({
  input,
  prompt,
  draft,
  answered,
  disabled,
  stage,
  onChange,
  onSend,
  onMic,
}: {
  input: Ref<HTMLTextAreaElement>;
  prompt: Prompt;
  draft: string;
  answered: boolean;
  disabled: boolean;
  stage: Stage | null;
  onChange: (text: string) => void;
  onSend: (text: string) => void;
  onMic: () => void;
}) {
  const t = copy[prompt.language];
  const dictating = !!stage;
  const disableShortcut =
    disabled || dictating || (prompt.interview && !!draft.trim());
  const choices = prompt.choices.filter(
    (option) => option !== copy.en.reviewNow && option !== copy.hi.reviewNow,
  );

  return (
    <>
      {!answered && choices.length > 0 && (
        <div className={"choices " + prompt.field}>
          {choices.map((option) => (
            <button
              disabled={disableShortcut}
              key={option}
              onClick={() => onSend(option)}
            >
              {option}
            </button>
          ))}
        </div>
      )}
      <form
        className="composer"
        onSubmit={(event) => {
          event.preventDefault();
          onSend(draft);
        }}
      >
        <textarea
          ref={input}
          aria-label={t.answer}
          placeholder={t.placeholder}
          value={draft}
          autoComplete="off"
          spellCheck={false}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={(event) => {
            if (
              event.key === "Enter" &&
              !event.shiftKey &&
              !event.nativeEvent.isComposing
            ) {
              event.preventDefault();
              onSend(draft);
            }
          }}
          rows={1}
          maxLength={1000}
          readOnly={answered || dictating}
        />
        {(!dictating || stage === "recording") && (
          <button
            type="button"
            className={"icon-btn mic" + (dictating ? " recording" : "")}
            disabled={!!draft.trim() || answered || disabled}
            aria-label={dictating ? t.stop : t.record}
            title={dictating ? t.stop : t.record}
            onClick={onMic}
          >
            {dictating ? (
              <Square size={18} fill="currentColor" />
            ) : (
              <Mic size={22} />
            )}
          </button>
        )}
        <button
          type="submit"
          className="send"
          disabled={!draft.trim() || answered || disabled || dictating}
          aria-label={t.send}
        >
          <SendHorizontal size={22} />
        </button>
      </form>
    </>
  );
}
