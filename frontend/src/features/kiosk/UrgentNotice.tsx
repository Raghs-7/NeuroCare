import { TriangleAlert } from "lucide-react";

export function UrgentNotice({
  text,
  language,
  voice = false,
}: {
  text: string;
  language: string;
  voice?: boolean;
}) {
  return (
    <div
      className={voice ? "emergency voice-alert" : "emergency"}
      role="alert"
      lang={language}
    >
      <TriangleAlert size={voice ? 23 : 26} />
      <p>{text}</p>
    </div>
  );
}
