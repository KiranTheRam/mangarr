import { Icon, type IconName } from "./Icon";
import { NavLink } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, appVersion } from "../api/client";
import type { LibraryIssue, QueueItem } from "../api/types";
import { paletteShortcut } from "./CommandPalette";

const items: { to: string; label: string; icon: IconName }[] = [
  { to: "/", label: "Library", icon: "library" },
  { to: "/add", label: "Add New", icon: "add" },
  { to: "/calendar", label: "Calendar", icon: "calendar" },
  { to: "/activity", label: "Activity", icon: "activity" },
  { to: "/wanted", label: "Wanted", icon: "wanted" },
  { to: "/issues", label: "Issues", icon: "warning" },
  { to: "/settings", label: "Settings", icon: "settings" },
];

export default function Sidebar({ onSearch }: { onSearch: () => void }) {
  const { data: queue } = useQuery({
    queryKey: ["queue"],
    queryFn: () => api.get<QueueItem[]>("/queue"),
    refetchInterval: 3000,
  });
  const { data: issues } = useQuery({
    queryKey: ["issues", false],
    queryFn: () => api.get<LibraryIssue[]>("/issues?ignored=false"),
    refetchInterval: 30000,
  });

  return (
    <div className="sidebar">
      <div className="sidebar-logo">
        <img className="logo-mark" src="/mangarr-icon.svg" alt="" />
        <span className="logo-text">mangarr</span>
      </div>
      <button type="button" className="sidebar-search" title="Go to…" onClick={onSearch}>
        <span className="icon"><Icon name="search" /></span>
        <span className="nav-label">Go to…</span>
        <kbd>{paletteShortcut}</kbd>
      </button>
      <nav>
        {items.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            end={item.to === "/"}
            className={({ isActive }) => `nav-item${isActive ? " active" : ""}`}
            title={item.label}
          >
            <span className="icon"><Icon name={item.icon} /></span>
            <span className="nav-label">{item.label}</span>
            {item.to === "/activity" && queue && queue.length > 0 && (
              <span className="nav-badge">{queue.length}</span>
            )}
            {item.to === "/issues" && issues && issues.length > 0 && (
              <span className="nav-badge warning">{issues.length}</span>
            )}
          </NavLink>
        ))}
      </nav>
      <div className="sidebar-footer">v{appVersion()}</div>
    </div>
  );
}
