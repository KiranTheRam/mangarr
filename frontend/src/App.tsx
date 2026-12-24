import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Navigate, Route, Routes } from "react-router-dom";
import { api } from "./api/client";
import { setSuwayomiLabels } from "./sources";
import CommandPalette from "./components/CommandPalette";
import Sidebar from "./components/Sidebar";
import Library from "./pages/Library";
import AddSeries from "./pages/AddSeries";
import Calendar from "./pages/Calendar";
import ImportLists from "./pages/ImportLists";
import LibraryImport from "./pages/LibraryImport";
import SeriesDetail from "./pages/SeriesDetail";
import Activity from "./pages/Activity";
import Wanted from "./pages/Wanted";
import Settings from "./pages/Settings";
import Issues from "./pages/Issues";

export default function App() {
  const [paletteOpen, setPaletteOpen] = useState(false);
  // set while rendering, so the pages below already see the names
  const { data: labels } = useQuery({
    queryKey: ["source-labels"],
    queryFn: () => api.get<Record<string, string>>("/sources/labels"),
    staleTime: Infinity,
  });
  if (labels) setSuwayomiLabels(labels);
  return (
    <div className="app">
      <Sidebar onSearch={() => setPaletteOpen(true)} />
      <CommandPalette open={paletteOpen} setOpen={setPaletteOpen} />
      <div className="main">
        <Routes>
          <Route path="/" element={<Library />} />
          <Route path="/add" element={<AddSeries />} />
          <Route path="/add/import" element={<LibraryImport />} />
          <Route path="/add/lists" element={<ImportLists />} />
          <Route path="/calendar" element={<Calendar />} />
          <Route path="/series/:id" element={<SeriesDetail />} />
          <Route path="/activity" element={<Activity />} />
          <Route path="/wanted" element={<Wanted />} />
          <Route path="/issues" element={<Issues />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </div>
    </div>
  );
}
