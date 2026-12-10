'use client';

import { useRef, useState } from 'react';
import { Camera, Check, Loader2, Plus, X } from 'lucide-react';
import { useTranslations } from 'next-intl';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ApiError } from '@/lib/api';
import { useDescribeError } from '@/lib/errors';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import { ACCEPTED_IMAGE_INPUT } from '@/lib/image-types';
import {
  buildConfirmBody,
  initialChoice,
  useAnalyzeSelfie,
  useConfirmSelfie,
  type SelfieAnalysis,
  type SelfieChoice,
  type SelfieGarment,
} from '@/lib/hooks/use-selfie';
import { cn } from '@/lib/utils';

// Matches the backend's selfie_matcher.UNSURE_BELOW.
const UNSURE_BELOW = 0.5;

interface SelfieLogDialogProps {
  open: boolean;
  onClose: () => void;
}

/** Shows one box of the selfie by scaling the photo so the box fills the tile. */
function GarmentCrop({ imageUrl, garment, label }: { imageUrl: string; garment: SelfieGarment; label: string }) {
  const { left, top, width, height } = garment;
  const x = width >= 1 ? 0 : (left / (1 - width)) * 100;
  const y = height >= 1 ? 0 : (top / (1 - height)) * 100;
  return (
    <div
      role="img"
      aria-label={label}
      className="h-20 w-20 shrink-0 rounded-md border bg-muted bg-no-repeat"
      style={{
        backgroundImage: `url("${imageUrl}")`,
        backgroundSize: `${100 / width}% ${100 / height}%`,
        backgroundPosition: `${x}% ${y}%`,
      }}
    />
  );
}

export function SelfieLogDialog({ open, onClose }: SelfieLogDialogProps) {
  const t = useTranslations('history.selfie');
  const tc = useTranslations('common');
  const describeError = useDescribeError();
  const typeLabel = useTypeLabel();
  const analyze = useAnalyzeSelfie();
  const confirm = useConfirmSelfie();
  const fileInput = useRef<HTMLInputElement>(null);
  const [analysis, setAnalysis] = useState<SelfieAnalysis | null>(null);
  const [choices, setChoices] = useState<SelfieChoice[]>([]);

  const reset = () => {
    setAnalysis(null);
    setChoices([]);
    analyze.reset();
    confirm.reset();
  };

  const close = () => {
    reset();
    onClose();
  };

  const errorMessage = (error: unknown, fallback: string) => {
    if (error instanceof ApiError && error.status === 429) return t('errors.rateLimited');
    if (error instanceof ApiError && error.code === 'AI_VISION_DISABLED') {
      return t('errors.visionDisabled');
    }
    if (error instanceof ApiError && error.code === 'AI_UNREACHABLE') {
      return t('errors.aiUnreachable');
    }
    return describeError(error, fallback);
  };

  const handleFile = (file: File | undefined) => {
    if (!file) return;
    analyze.mutate(file, {
      onSuccess: (result) => {
        setAnalysis(result);
        setChoices(result.garments.map(initialChoice));
      },
    });
  };

  const setChoice = (index: number, choice: SelfieChoice) =>
    setChoices((all) => all.map((c, i) => (i === index ? choice : c)));

  const body = analysis ? buildConfirmBody(analysis, choices) : null;
  const total = body ? body.item_ids.length + body.new_garments.length : 0;

  const handleConfirm = () => {
    if (!body || total === 0) return;
    confirm.mutate(body, {
      onSuccess: (result) => {
        toast.success(t('logged', { count: result.item_ids.length, added: result.new_item_ids.length }));
        close();
      },
      onError: (error) => toast.error(errorMessage(error, t('confirmFailed'))),
    });
  };

  return (
    <Dialog open={open} onOpenChange={(isOpen) => !isOpen && close()}>
      <DialogContent className="max-w-2xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t('title')}</DialogTitle>
          <DialogDescription>{t('description')}</DialogDescription>
        </DialogHeader>

        <input
          ref={fileInput}
          type="file"
          accept={ACCEPTED_IMAGE_INPUT}
          className="hidden"
          data-testid="selfie-input"
          onChange={(e) => {
            handleFile(e.target.files?.[0]);
            e.target.value = '';
          }}
        />

        {!analysis && (
          <div className="flex flex-col items-center gap-3 rounded-md border border-dashed p-8 text-center">
            {analyze.isPending ? (
              <>
                <Loader2 className="h-6 w-6 animate-spin" />
                <p className="text-sm">{t('analyzing')}</p>
                <p className="text-xs text-muted-foreground">{t('analyzingHint')}</p>
              </>
            ) : (
              <>
                <Camera className="h-8 w-8 text-muted-foreground" />
                <Button onClick={() => fileInput.current?.click()}>{t('choosePhoto')}</Button>
                <p className="text-xs text-muted-foreground">{t('photoHint')}</p>
              </>
            )}
            {analyze.isError && (
              <p className="text-sm text-destructive">
                {errorMessage(analyze.error, t('analyzeFailed'))}
              </p>
            )}
          </div>
        )}

        {analysis && analysis.garments.length === 0 && (
          <div className="space-y-3 text-sm">
            <p>{t('noneFound')}</p>
            <Button variant="outline" onClick={reset}>
              {t('tryAnother')}
            </Button>
          </div>
        )}

        {analysis && analysis.garments.length > 0 && (
          <ul className="space-y-4">
            {analysis.garments.map((garment, index) => {
              const choice = choices[index];
              const label = t('garmentLabel', { number: index + 1, type: typeLabel(garment.type) });
              return (
                <li key={index} className="flex gap-3" data-testid={`selfie-garment-${index + 1}`}>
                  <GarmentCrop imageUrl={analysis.image_url} garment={garment} label={label} />
                  <div className="min-w-0 flex-1 space-y-2">
                    <p className="text-sm font-medium">{label}</p>
                    {garment.candidates.length > 0 && (
                    <div className="flex flex-wrap gap-2">
                      {garment.candidates.map((candidate) => {
                        const selected = choice?.kind === 'item' && choice.itemId === candidate.id;
                        return (
                          <button
                            key={candidate.id}
                            type="button"
                            aria-pressed={selected}
                            aria-label={t('pickItem', { name: candidate.name || typeLabel(candidate.type) })}
                            onClick={() => setChoice(index, { kind: 'item', itemId: candidate.id })}
                            className={cn(
                              'relative h-16 w-16 overflow-hidden rounded-md border-2',
                              selected ? 'border-primary' : 'border-transparent opacity-70',
                            )}
                          >
                            {candidate.thumbnail_url && (
                              // eslint-disable-next-line @next/next/no-img-element
                              <img
                                src={candidate.thumbnail_url}
                                alt=""
                                className="h-full w-full object-cover"
                              />
                            )}
                            {selected && (
                              <Check className="absolute right-0.5 top-0.5 h-4 w-4 rounded-full bg-primary p-0.5 text-primary-foreground" />
                            )}
                          </button>
                        );
                      })}
                    </div>
                    )}
                    <div className="flex flex-wrap gap-2">
                      <Button
                        type="button"
                        size="sm"
                        variant={choice?.kind === 'new' ? 'default' : 'outline'}
                        aria-pressed={choice?.kind === 'new'}
                        onClick={() => setChoice(index, { kind: 'new' })}
                      >
                        <Plus className="mr-1 h-4 w-4" />
                        {t('addNew')}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant={choice?.kind === 'skip' ? 'secondary' : 'ghost'}
                        aria-pressed={choice?.kind === 'skip'}
                        onClick={() => setChoice(index, { kind: 'skip' })}
                      >
                        <X className="mr-1 h-4 w-4" />
                        {t('skip')}
                      </Button>
                    </div>
                    {garment.proposal === 'match' &&
                      choice?.kind === 'item' &&
                      choice.itemId === garment.match_item_id && (
                        <p
                          className={cn(
                            'text-xs',
                            garment.confidence < UNSURE_BELOW
                              ? 'text-amber-600 dark:text-amber-400'
                              : 'text-muted-foreground',
                          )}
                        >
                          {garment.confidence < UNSURE_BELOW
                            ? t('unsureHint')
                            : t('matchHint', { percent: Math.round(garment.confidence * 100) })}
                        </p>
                      )}
                  </div>
                </li>
              );
            })}
          </ul>
        )}

        {analysis && (
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Button variant="ghost" size="sm" onClick={reset}>
              {t('tryAnother')}
            </Button>
            <div className="flex items-center gap-2">
              <Button variant="ghost" onClick={close}>
                {tc('cancel')}
              </Button>
              <Button disabled={total === 0 || confirm.isPending} onClick={handleConfirm}>
                {confirm.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                {t('confirm', { count: total, added: body?.new_garments.length ?? 0 })}
              </Button>
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}
