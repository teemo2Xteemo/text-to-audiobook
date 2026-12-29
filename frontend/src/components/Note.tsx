import type { ReactNode } from "react";

import { friendlyError } from "../lib/jobUi";

type NoteProps = {
  title: string;
  children?: ReactNode;
  actions?: ReactNode;
  /** An error is announced at once. Other notes are read when the user gets there. */
  tone?: "info" | "error";
};

export function Note({ title, children, actions, tone = "info" }: NoteProps) {
  return (
    <div className={`note note-${tone}`} role={tone === "error" ? "alert" : "status"}>
      <div className="note-text">
        <strong>{title}</strong>
        {children}
      </div>
      {actions ? <div className="note-actions">{actions}</div> : null}
    </div>
  );
}

export function TechnicalDetails({ type, message }: { type?: string | null; message?: string | null }) {
  const { details } = friendlyError(type, message);
  return details ? (
    <details className="technical">
      <summary>Technical details</summary>
      <code>{details}</code>
    </details>
  ) : null;
}
