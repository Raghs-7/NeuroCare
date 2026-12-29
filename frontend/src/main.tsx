import { lazy, StrictMode, Suspense } from "react";
import { createRoot } from "react-dom/client";
import "@fontsource-variable/dm-sans/wght.css";
import "@fontsource-variable/noto-sans-devanagari/wght.css";
import "./style.css";

const Kiosk = lazy(() =>
  import("./features/kiosk/Kiosk").then(({ Kiosk }) => ({ default: Kiosk })),
);
const Portal = lazy(() =>
  import("./features/team/Portal").then(({ Portal }) => ({ default: Portal })),
);

const path = window.location.pathname.replace(/\/$/, "");
const area = path === "/doctor" ? "doctor" : path === "/staff" ? "staff" : null;
if (area)
  document.title =
    area === "doctor"
      ? "NeuroCare · Doctor dashboard"
      : "NeuroCare · Staff dashboard";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <Suspense fallback={<p role="status">Loading…</p>}>
      {area ? <Portal area={area} /> : <Kiosk />}
    </Suspense>
  </StrictMode>,
);
