import type { ReactNode } from "react";

export type Option = { value: string; label: string; disabled?: boolean };

export function SelectField({
  id,
  label,
  value,
  options,
  onChange,
}: {
  id: string;
  label: string;
  value: string;
  options: readonly Option[];
  onChange: (value: string) => void;
}) {
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      <select id={id} value={value} onChange={(event) => onChange(event.target.value)}>
        {options.map((option) => (
          <option key={option.value} value={option.value} disabled={option.disabled}>
            {option.label}
          </option>
        ))}
      </select>
    </div>
  );
}

export function RadioCard({
  name,
  label,
  detail,
  checked,
  onChange,
  children,
}: {
  name: string;
  label: string;
  detail?: string;
  checked: boolean;
  onChange: () => void;
  children?: ReactNode;
}) {
  return (
    <div className="pick">
      <label>
        <input type="radio" name={name} checked={checked} onChange={onChange} aria-label={label} />
        <span>
          <strong>{label}</strong>
          {detail ? <small>{detail}</small> : null}
        </span>
      </label>
      {children}
    </div>
  );
}
