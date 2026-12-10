import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useSession } from 'next-auth/react';
import {
  API_BASE_PATH,
  api,
  apiErrorFromBody,
  getAccessToken,
  networkErrorNow,
} from '@/lib/api';
import {
  invalidateEveryItemWearCache,
  invalidateOutfitCaches,
} from '@/lib/hooks/cache-invalidation';
import { queryKeys } from '@/lib/hooks/query-keys';
import { applySessionToken } from '@/lib/hooks/use-session-token';
import type { Box } from '@/lib/split-boxes';

export interface SelfieCandidate {
  id: string;
  type: string;
  name: string | null;
  colors: string[];
  thumbnail_url: string | null;
}

export type SelfieProposal = 'match' | 'new' | 'skip';

export interface SelfieGarment extends Box {
  type: string;
  colors: string[];
  proposal: SelfieProposal;
  match_item_id: string | null;
  confidence: number;
  candidates: SelfieCandidate[];
}

export interface SelfieAnalysis {
  selfie_id: string;
  image_url: string;
  garments: SelfieGarment[];
}

export interface SelfieConfirmBody {
  selfie_id: string;
  item_ids: string[];
  new_garments: (Box & { type: string })[];
}

interface SelfieConfirmResponse {
  outfit_id: string;
  item_ids: string[];
  new_item_ids: string[];
}

/** Uploads a selfie and gets back the garments with a proposed match each. Creates nothing. */
export function useAnalyzeSelfie() {
  const { data: session } = useSession();

  return useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: async (file: File): Promise<SelfieAnalysis> => {
      const token = session?.accessToken || getAccessToken();
      const form = new FormData();
      form.append('image', file);
      let response: Response;
      try {
        response = await fetch(`${API_BASE_PATH}/selfie/analyze`, {
          method: 'POST',
          body: form,
          credentials: 'include',
          headers: token ? { Authorization: `Bearer ${token}` } : {},
        });
      } catch {
        throw networkErrorNow();
      }
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw apiErrorFromBody(response.status, data);
      }
      return response.json();
    },
  });
}

/** Saves the reviewed look as an outfit worn today, adding only the garments marked new. */
export function useConfirmSelfie() {
  const queryClient = useQueryClient();
  const { data: session } = useSession();

  return useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: async (body: SelfieConfirmBody) => {
      applySessionToken(session);
      return api.post<SelfieConfirmResponse>('/selfie/confirm', body);
    },
    onSuccess: (result) => {
      invalidateOutfitCaches(queryClient, result.outfit_id);
      invalidateEveryItemWearCache(queryClient);
      queryClient.invalidateQueries({ queryKey: queryKeys.taggingProgress });
    },
  });
}

/** What each garment's review choice means for the confirm request. */
export type SelfieChoice = { kind: 'item'; itemId: string } | { kind: 'new' } | { kind: 'skip' };

export function initialChoice(garment: SelfieGarment): SelfieChoice {
  if (garment.proposal === 'match' && garment.match_item_id) {
    return { kind: 'item', itemId: garment.match_item_id };
  }
  return garment.proposal === 'new' ? { kind: 'new' } : { kind: 'skip' };
}

export function buildConfirmBody(
  analysis: SelfieAnalysis,
  choices: SelfieChoice[],
): SelfieConfirmBody {
  const itemIds: string[] = [];
  const newGarments: SelfieConfirmBody['new_garments'] = [];
  analysis.garments.forEach((garment, index) => {
    const choice = choices[index];
    if (choice?.kind === 'item') {
      if (!itemIds.includes(choice.itemId)) itemIds.push(choice.itemId);
    } else if (choice?.kind === 'new') {
      const { left, top, width, height, type } = garment;
      newGarments.push({ left, top, width, height, type });
    }
  });
  return { selfie_id: analysis.selfie_id, item_ids: itemIds, new_garments: newGarments };
}
