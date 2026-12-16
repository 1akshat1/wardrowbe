'use client';

import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { useSession } from 'next-auth/react';
import { useEffect } from 'react';
import { api } from '@/lib/api';
import { queryKeys } from '@/lib/hooks/query-keys';
import { useFeatures } from '@/lib/hooks/use-features';
import { applySessionToken } from '@/lib/hooks/use-session-token';
import type { Item, ItemListResponse } from '@/lib/types';
import type { BulkBatchResponse } from '@/lib/bulk-batches';
import { drainBulkAction, type BulkOperationParams } from '@/lib/hooks/use-items';

export const RENDER_POLL_MS = 5000;

export function useRenderEnabled(): boolean {
  const { data } = useFeatures();
  return data?.render === true;
}

// The render endpoints answer with the whole item; put it everywhere it is cached so the
// grid and the open dialog both switch images without a list refetch.
export function putItem(queryClient: QueryClient, item: Item) {
  const replace = (old: Item): Item => (old.id === item.id ? { ...old, ...item } : old);
  queryClient.setQueriesData(
    { queryKey: queryKeys.items.all },
    (old: ItemListResponse | undefined) =>
      old?.items ? { ...old, items: old.items.map(replace) } : old,
  );
  queryClient.setQueryData<Item>(queryKeys.item(item.id), (old) => (old ? replace(old) : item));
}

function useItemMutation<V>(request: (vars: V) => Promise<Item>) {
  const queryClient = useQueryClient();
  const { data: session } = useSession();
  return useMutation({
    mutationFn: (vars: V) => {
      applySessionToken(session);
      return request(vars);
    },
    onSuccess: (item) => putItem(queryClient, item),
  });
}

export function useQueueRender() {
  return useItemMutation((id: string) => api.post<Item>(`/items/${id}/render`));
}

export function useSetRenderDisplay() {
  return useItemMutation(({ id, show }: { id: string; show: boolean }) =>
    api.patch<Item>(`/items/${id}/render/display`, { show }),
  );
}

export function useDeleteRender() {
  return useItemMutation((id: string) => api.delete<Item>(`/items/${id}/render`));
}

// Polls one item while its render is pending and pushes each answer into the caches.
export function useRenderPoll(itemId: string, pending: boolean) {
  const queryClient = useQueryClient();
  const { data } = useQuery({
    queryKey: queryKeys.renderPoll(itemId),
    queryFn: () => api.get<Item>(`/items/${itemId}`),
    enabled: pending,
    refetchInterval: pending ? RENDER_POLL_MS : false,
    gcTime: 0,
  });
  useEffect(() => {
    if (data) putItem(queryClient, data);
  }, [data, queryClient]);
}

export interface BulkRenderResponse extends BulkBatchResponse {
  queued: number;
  skipped: number;
  already_done: number;
  failed: number;
}

// Queues renders for a selection. Items that already have a render or are rendering are
// skipped server-side, so a bulk run never spends Codex quota on a redo.
export function useBulkRender() {
  const queryClient = useQueryClient();
  const { data: session } = useSession();
  return useMutation({
    mutationFn: (params: BulkOperationParams) => {
      applySessionToken(session);
      return drainBulkAction<BulkRenderResponse>('/items/bulk/render', params, [
        'queued',
        'skipped',
        'already_done',
        'failed',
      ]);
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.items.all }),
  });
}
