import { FolderOpen } from "lucide-react";
import type { Prompt } from "../../api/screening";
import { copy } from "./copy";

// The prompt supplies the editable summary and actions. Only show visit
// preparation alongside that summary or its confirmation.
export function Review({ prompt }: { prompt: Prompt }) {
  if (
    prompt.urgent ||
    (!prompt.complete && prompt.field !== "review") ||
    !prompt.preparation?.length
  )
    return null;
  const t = copy[prompt.language];
  return (
    <section className="visit-prep" aria-label={t.bring}>
      <h2>
        <FolderOpen size={21} /> {t.bring}
      </h2>
      <ul>
        {prompt.preparation.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ul>
    </section>
  );
}
