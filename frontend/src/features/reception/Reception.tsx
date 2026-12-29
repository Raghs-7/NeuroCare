import { useEffect, useMemo, useState } from "react";
import { ChevronDown, MapPinned } from "lucide-react";
import { patientClient, type Language } from "../../api/screening";
import type { Item } from "../../api/contracts";
import { request } from "../../api/transport";
import { Modal } from "../../components/Modal";
import { Appointments } from "./Appointments";
import { desk } from "./copy";

export function Reception({
  language,
  token,
  onClose,
  onExpired,
}: {
  language: Language;
  token?: string;
  onClose: () => void;
  onExpired: (message?: string) => void;
}) {
  const t = desk[language];
  const [items, setItems] = useState<Item[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [revision, setRevision] = useState(0);
  const api = useMemo(
    () => (token ? patientClient(token, onExpired) : null),
    [token, onExpired],
  );
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    async function load() {
      const response = await request("reception?language=" + language, {
        signal,
        timeoutMs: 10_000,
      });
      const data: { items: Item[] } = await response.json();
      if (!signal.aborted) setItems(data.items);
    }
    load().catch(() => {
      if (!signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [language, revision]);
  return (
    <Modal title={t.reception} closeLabel={t.close} onClose={onClose}>
      <div className="reception">
        <p className="muted">{t.demo}</p>
        {api ? (
          <Appointments language={language} api={api} />
        ) : (
          <p className="desk-hint">{t.publicHelp}</p>
        )}
        <h3 className="desk-title">
          <MapPinned size={18} />
          {t.guide}
        </h3>
        {failed ? (
          <p className="error" role="alert">
            {t.failed}
            <button
              className="text-btn"
              onClick={() => {
                setFailed(false);
                setRevision((r) => r + 1);
              }}
            >
              {t.retry}
            </button>
          </p>
        ) : !items ? (
          <p role="status" className="muted">
            {t.loading}
          </p>
        ) : (
          items.map((item) => (
            <details key={item.id}>
              <summary>
                {item.question}
                <ChevronDown size={18} />
              </summary>
              <p className="muted">{item.answer}</p>
            </details>
          ))
        )}
      </div>
    </Modal>
  );
}
