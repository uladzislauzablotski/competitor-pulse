import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import {
  addCompetitor,
  getCompetitor,
  getStats,
  listCompetitors,
  listSnapshots,
  removeCompetitor,
} from "../api/client";

const REFRESH_MS = 15_000;
const MAX_AUTO_REFRESH_PAGES = 3;

export function useCompetitors() {
  return useQuery({ queryKey: ["competitors"], queryFn: listCompetitors, refetchInterval: REFRESH_MS });
}

export function useCompetitor(id: string) {
  return useQuery({
    queryKey: ["competitor", id],
    queryFn: () => getCompetitor(id),
    refetchInterval: REFRESH_MS,
  });
}

export function useSnapshots(id: string, changedOnly: boolean, enabled: boolean) {
  return useInfiniteQuery({
    queryKey: ["snapshots", id, changedOnly],
    queryFn: ({ pageParam }) => listSnapshots(id, { before: pageParam, changedOnly }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.nextCursor,
    // Refetching an infinite query re-fetches every loaded page; keep auto-refresh cheap by pausing it
    // once the user has paged far back (the first page still refreshes on focus / toggle).
    refetchInterval: (query) =>
      (query.state.data?.pages.length ?? 1) <= MAX_AUTO_REFRESH_PAGES ? REFRESH_MS : false,
    placeholderData: keepPreviousData,
    enabled,
  });
}

export function useStats() {
  return useQuery({ queryKey: ["stats"], queryFn: getStats, refetchInterval: REFRESH_MS });
}

export function useAddCompetitor() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: addCompetitor,
    onSuccess: (_data, id) =>
      Promise.all([
        client.invalidateQueries({ queryKey: ["competitors"] }),
        client.invalidateQueries({ queryKey: ["competitor", id] }),
        client.invalidateQueries({ queryKey: ["snapshots", id] }),
      ]),
  });
}

export function useRemoveCompetitor() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: removeCompetitor,
    onSettled: (_data, _error, id) =>
      Promise.all([
        client.invalidateQueries({ queryKey: ["competitors"] }),
        client.invalidateQueries({ queryKey: ["competitor", id] }),
      ]),
  });
}
