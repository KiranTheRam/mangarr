import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { SourceFailure } from "../api/types";
import { sourceLabel } from "../sources";

export function useFailingSources(enabled = true) {
  return useQuery({
    queryKey: ["failing-sources"],
    queryFn: () => api.get<SourceFailure[]>("/sources/failing"),
    enabled,
    // a search changes the answer, so never reuse an earlier one
    staleTime: 0,
  });
}

/** Tells "nothing found" apart from "could not ask" once a search is done. */
export function FailingSources({ searched }: { searched: boolean }) {
  const { data } = useFailingSources(searched);
  if (!searched || !data || data.length === 0) return null;
  return (
    <p className="form-hint warn">
      Results may be missing: {data.map((f) => `${sourceLabel(f.source_name)} ${f.reason}`).join("; ")}.
    </p>
  );
}
