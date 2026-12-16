'use client';

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useSession } from 'next-auth/react';
import { api } from '@/lib/api';
import { queryKeys } from '@/lib/hooks/query-keys';
import { useFeatures } from '@/lib/hooks/use-features';
import { putItem } from '@/lib/hooks/use-render';
import { applySessionToken } from '@/lib/hooks/use-session-token';
import type { Item } from '@/lib/types';

export const LOOKUP_POLL_MS = 4000;

export interface ProductInfo {
  url: string;
  name: string | null;
  brand: string | null;
  price: string | null;
  currency: string | null;
  material: string | null;
  description: string | null;
  images: string[];
  blocked: boolean;
  source: 'page' | 'ai';
}

export interface Candidate {
  title: string;
  url: string;
  retailer: string | null;
  price: string | null;
}

export interface AILookupState {
  status: 'none' | 'pending' | 'ready' | 'failed';
  mode: 'guess' | 'read' | null;
  url: string | null;
  error: string | null;
  candidates: Candidate[];
  product: ProductInfo | null;
}

export interface ApplyLookupRequest {
  name?: string | null;
  brand?: string | null;
  purchase_price?: string | null;
  notes?: string | null;
  product_url?: string | null;
  image_urls?: string[];
  display_image_url?: string | null;
}

export interface ApplyLookupResponse {
  item: Item;
  images_added: number;
  images_failed: number;
  display_set: boolean;
}

export function useProductAIEnabled(): boolean {
  const { data } = useFeatures();
  return data?.product_ai === true;
}

function useAuthed<V, R>(request: (vars: V) => Promise<R>) {
  const { data: session } = useSession();
  return (vars: V) => {
    applySessionToken(session);
    return request(vars);
  };
}

export function useLookupLink(itemId: string) {
  const fn = useAuthed((url: string) =>
    api.post<ProductInfo>(`/items/${itemId}/lookup/link`, { url }),
  );
  return useMutation({ mutationFn: fn });
}

export function useStartAILookup(itemId: string) {
  const queryClient = useQueryClient();
  const fn = useAuthed((vars: { mode: 'guess' | 'read'; url?: string }) =>
    api.post<AILookupState>(`/items/${itemId}/lookup/ai`, vars),
  );
  return useMutation({
    mutationFn: fn,
    onSuccess: (state) => queryClient.setQueryData(queryKeys.productLookup(itemId), state),
  });
}

// The AI lookup runs as a worker job; this polls its state while it is pending.
export function useAILookupState(itemId: string, enabled: boolean) {
  const { data: session } = useSession();
  return useQuery({
    queryKey: queryKeys.productLookup(itemId),
    queryFn: () => {
      applySessionToken(session);
      return api.get<AILookupState>(`/items/${itemId}/lookup/ai`);
    },
    enabled,
    refetchInterval: (query) => (query.state.data?.status === 'pending' ? LOOKUP_POLL_MS : false),
    gcTime: 0,
  });
}

export function useApplyLookup(itemId: string) {
  const queryClient = useQueryClient();
  const fn = useAuthed((body: ApplyLookupRequest) =>
    api.post<ApplyLookupResponse>(`/items/${itemId}/lookup/apply`, body),
  );
  return useMutation({
    mutationFn: fn,
    onSuccess: (data) => putItem(queryClient, data.item),
  });
}
