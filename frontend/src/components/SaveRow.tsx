import type { ReactNode } from "react";

import { apiBaseUrl } from "../lib/env";
import { playerSrc } from "../lib/jobUi";
import { Icon } from "./Icon";

export function SaveRow({
  title,
  detail,
  children,
  below,
}: {
  title: string;
  detail: string | null;
  children: ReactNode;
  below?: ReactNode;
}) {
  return (
    <div className="save-row">
      <div className="save-row-main">
        <div>
          <strong>{title}</strong>
          {detail ? <span>{detail}</span> : null}
        </div>
        {children}
      </div>
      {below}
    </div>
  );
}

export function SaveLink({ href, label, main = false }: { href: string; label: string; main?: boolean }) {
  return (
    <a
      className={main ? "button button-main" : "button"}
      href={playerSrc(apiBaseUrl(), href)}
      download
      aria-label={label}
    >
      <Icon name="down" size={18} />
      Save
    </a>
  );
}
