'use client';

import { AlertCircle, Loader2, RefreshCw, Sparkles, Trash2 } from 'lucide-react';
import { useTranslations } from 'next-intl';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { useDescribeError } from '@/lib/errors';
import {
  useDeleteRender,
  useQueueRender,
  useRenderEnabled,
  useRenderPoll,
  useSetRenderDisplay,
} from '@/lib/hooks/use-render';
import type { Item } from '@/lib/types';

// "Clean image": an AI-drawn flat lay of the item, kept next to the real photo.
export function ItemRenderPanel({ item }: { item: Item }) {
  const t = useTranslations('wardrobe.render');
  const describeError = useDescribeError();
  const enabled = useRenderEnabled();
  const queue = useQueueRender();
  const display = useSetRenderDisplay();
  const remove = useDeleteRender();
  const status = item.render_status ?? null;
  useRenderPoll(item.id, status === 'pending');

  if (!enabled && status !== 'ready') return null;

  const fail = (error: unknown) => toast.error(describeError(error, t('failed')));
  const start = () => queue.mutate(item.id, { onError: fail });
  const busy = queue.isPending || display.isPending || remove.isPending;

  if (status === 'pending' || queue.isPending) {
    return (
      <div className="flex items-center gap-3 rounded-lg border p-3" data-testid="render-pending">
        <Loader2 className="h-5 w-5 shrink-0 animate-spin text-muted-foreground" />
        <div className="min-w-0 text-sm">
          <p className="font-medium">{t('creating')}</p>
          <p className="text-xs text-muted-foreground">{t('creatingHint')}</p>
        </div>
      </div>
    );
  }

  if (status === 'ready') {
    const showing = !!item.show_render;
    const official = item.render_source === 'official';
    const choose = (show: boolean) => {
      if (show !== showing) display.mutate({ id: item.id, show }, { onError: fail });
    };
    return (
      <div className="space-y-2 rounded-lg border p-3" data-testid="render-ready">
        <div className="grid grid-cols-2 gap-1 rounded-md bg-muted p-1" role="group" aria-label={t('show')}>
          {[false, true].map((show) => (
            <button
              key={String(show)}
              type="button"
              onClick={() => choose(show)}
              disabled={busy}
              aria-pressed={show === showing}
              className={`h-9 rounded text-sm font-medium transition-colors ${
                show === showing ? 'bg-background shadow-sm' : 'text-muted-foreground'
              }`}
            >
              {show ? (official ? t('official') : t('aiRender')) : t('photo')}
            </button>
          ))}
        </div>
        <div className="flex items-center justify-between gap-2">
          <p className="min-w-0 text-xs text-muted-foreground">
            {official ? t('officialHint') : t('inventedHint')}
          </p>
          <div className="flex shrink-0 gap-1">
            {enabled && (
              <Button variant="ghost" size="icon" onClick={start} disabled={busy} title={t('redo')} aria-label={t('redo')}>
                <RefreshCw className="h-4 w-4" />
              </Button>
            )}
            <Button
              variant="ghost"
              size="icon"
              onClick={() => remove.mutate(item.id, { onError: fail })}
              disabled={busy}
              title={t('remove')}
              aria-label={t('remove')}
            >
              <Trash2 className="h-4 w-4" />
            </Button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-2">
      {status === 'failed' && (
        <p className="flex items-start gap-2 text-xs text-amber-600 dark:text-amber-400" data-testid="render-failed">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
          <span className="min-w-0 break-words">{item.render_error || t('failed')}</span>
        </p>
      )}
      <button
        type="button"
        onClick={start}
        disabled={busy || item.status === 'archived'}
        className="flex w-full items-center gap-3 rounded-lg border p-3 text-left transition-colors hover:bg-muted/50 disabled:opacity-50"
        data-testid="render-create"
      >
        <Sparkles className="h-5 w-5 shrink-0 text-muted-foreground" />
        <span className="min-w-0">
          <span className="block text-sm font-medium">{status === 'failed' ? t('retry') : t('create')}</span>
          <span className="block text-xs text-muted-foreground">{t('createHint')}</span>
        </span>
      </button>
    </div>
  );
}
