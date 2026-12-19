import { useEffect, useId, useState } from "react";
import type { KeyboardEvent } from "react";
import type { Country } from "./types";

const regionNames = new Intl.DisplayNames(["zh-CN"], { type: "region", fallback: "none" });
const englishRegionNames = new Intl.DisplayNames(["en"], { type: "region", fallback: "none" });

export function CountrySelect({ countries, value, onChange }: {
  countries: Country[];
  value: string;
  onChange: (code: string) => void;
}) {
  const inputId = useId();
  const listId = `${inputId}-options`;
  const [draft, setDraft] = useState<string | null>(null);
  const [activeIndex, setActiveIndex] = useState(-1);
  const expanded = draft !== null;
  const query = (draft ?? "").normalize("NFKC").trim().toLowerCase();
  const options = countries.map((item) => ({
    ...item,
    displayName: regionNames.of(item.code) ?? item.name,
    englishName: item.name_en || englishRegionNames.of(item.code),
  }));
  const selected = options.find((item) => item.code === value);
  const matches = options.filter(({ code, name, englishName, displayName }) =>
    [code, name, englishName, displayName].some((text) => text?.toLowerCase().includes(query)));
  const exactCode = matches.find((item) => item.code.toLowerCase() === query);
  const results = exactCode ? [exactCode, ...matches.filter((item) => item !== exactCode)] : matches;
  const active = expanded ? results[activeIndex] : undefined;
  const activeId = active ? `${listId}-${active.code}` : undefined;

  useEffect(() => {
    if (activeId) document.getElementById(activeId)?.scrollIntoView({ block: "nearest" });
  }, [activeId]);

  function open() {
    setDraft((current) => current ?? "");
  }

  function close() {
    setDraft(null);
    setActiveIndex(-1);
  }

  function select(code: string) {
    onChange(code);
    close();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    switch (event.key) {
      case "ArrowDown":
        event.preventDefault();
        open();
        setActiveIndex((index) => Math.min(index + 1, results.length - 1));
        break;
      case "ArrowUp":
        event.preventDefault();
        open();
        setActiveIndex((index) => index < 0 ? results.length - 1 : Math.max(index - 1, 0));
        break;
      case "Enter": {
        event.preventDefault();
        const option = active ?? exactCode ?? (results.length === 1 ? results[0] : undefined);
        if (!expanded) open();
        else if (option) select(option.code);
        break;
      }
      case "Escape":
        if (expanded) {
          event.preventDefault();
          close();
        }
        break;
    }
  }

  return (
    <div className="country-picker" onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) close();
    }}>
      <label htmlFor={inputId}>国家或地区</label>
      <div className="country-field">
        <input id={inputId} role="combobox" aria-autocomplete="list" aria-expanded={expanded}
          aria-controls={expanded && results.length > 0 ? listId : undefined} aria-activedescendant={activeId}
          autoComplete="off" spellCheck={false} disabled={countries.length === 0}
          placeholder="名称或代码" value={draft ?? (selected ? `${selected.displayName} · ${selected.code}` : "")}
          onFocus={open} onClick={open} onKeyDown={handleKeyDown} onChange={(event) => {
            setDraft(event.target.value);
            setActiveIndex(-1);
          }} />
        <span className="country-chevron" aria-hidden="true" />
        {expanded && <div className="country-options" tabIndex={-1}>
          {results.length ? (
            <ul id={listId} role="listbox" aria-label="国家或地区">
              {results.map((item) => (
                <li key={item.code} id={`${listId}-${item.code}`} role="option" aria-selected={value === item.code}
                  className={active?.code === item.code ? "active" : undefined}
                  onMouseDown={(event) => event.preventDefault()} onClick={() => select(item.code)}>
                  {item.displayName} · {item.code}
                </li>
              ))}
            </ul>
          ) : <p role="status">没有匹配的国家或地区。</p>}
        </div>}
      </div>
    </div>
  );
}
