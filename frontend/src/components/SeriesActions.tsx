import { useEffect, useId, useRef, useState } from "react";
import { Icon, type IconName } from "./Icon";
import { Modal } from "./common";

type Action = {
  label: string;
  icon: IconName;
  hint?: string;
  disabled?: boolean;
  run: () => void;
};

type Group = { title: string; actions: Action[] };

// Match the phone layout in index.css, including landscape phones.
const phoneLayout = "(max-width: 700px), (pointer: coarse) and (max-height: 500px)";

/** Files and More menus on the series toolbar; phones get one bottom sheet. */
export default function SeriesActions({ files, series }: { files: Action[]; series: Action[] }) {
  const [phone, setPhone] = useState(() => window.matchMedia?.(phoneLayout).matches ?? false);
  useEffect(() => {
    const query = window.matchMedia?.(phoneLayout);
    if (!query) return;
    const update = () => setPhone(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);

  const fileGroup = { title: "Files", actions: files };
  const seriesGroup = { title: "Series", actions: series };
  if (phone) return <ActionMenu key="sheet" label="More" groups={[fileGroup, seriesGroup]} sheet />;
  return (
    <>
      <ActionMenu label="Files" groups={[fileGroup]} />
      <ActionMenu label="More" groups={[seriesGroup]} />
    </>
  );
}

function ActionMenu({ label, groups, sheet = false }: {
  label: "Files" | "More";
  groups: Group[];
  sheet?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const root = useRef<HTMLDivElement>(null);
  const id = useId();

  useEffect(() => {
    if (!open || sheet) return;
    const outside = (event: Event) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        trigger.current?.focus();
      }
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open, sheet]);

  const actions = (
    <div id={id} className="series-action-list">
      {groups.map(({ title, actions }) => (
        <div role="group" aria-label={title} key={title}>
          <h3>{title}</h3>
          {actions.map(({ label, hint, disabled, icon, run }) => (
            <button
              key={label}
              title={hint}
              disabled={disabled}
              className={icon === "close" ? "remove-series" : undefined}
              onClick={() => {
                setOpen(false);
                if (!sheet) trigger.current?.focus();
                run();
              }}
            >
              <Icon name={icon} /> {label}
            </button>
          ))}
        </div>
      ))}
    </div>
  );

  return (
    <div className="series-action-menu" ref={root}>
      <button
        className="btn"
        ref={trigger}
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        aria-haspopup={sheet ? "dialog" : undefined}
        onClick={(event) => {
          event.currentTarget.focus();
          setOpen(!open);
        }}
      >
        <Icon name={label === "Files" ? "folder" : "more"} /> {label}
        {label === "Files" && <Icon name="chevron-down" size={14} />}
      </button>
      {open && (sheet
        ? <Modal title="Series actions" onClose={() => setOpen(false)}>{actions}</Modal>
        : actions)}
    </div>
  );
}
