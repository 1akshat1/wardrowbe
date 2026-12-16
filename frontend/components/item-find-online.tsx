'use client';

import {
  ArrowLeft,
  Check,
  ChevronRight,
  ClipboardPaste,
  ExternalLink,
  Globe,
  Loader2,
  ScanSearch,
  Sparkles,
  Star,
} from 'lucide-react';
import { useTranslations } from 'next-intl';
import { useEffect, useMemo, useState } from 'react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { useDescribeError } from '@/lib/errors';
import {
  useAILookupState,
  useApplyLookup,
  useLookupLink,
  useProductAIEnabled,
  useStartAILookup,
  type ApplyLookupRequest,
  type ProductInfo,
} from '@/lib/hooks/use-product-lookup';
import type { Item } from '@/lib/types';

const MAX_EXTRA_PHOTOS = 4;

type Field = 'name' | 'brand' | 'price' | 'material' | 'link';

function materialNote(material: string) {
  return `Material: ${material}`;
}

// Text details from the AI fill gaps in what the page itself gave; the page's photos stay.
function mergeProduct(page: ProductInfo | null, ai: ProductInfo): ProductInfo {
  if (!page || page.url !== ai.url) return ai;
  return {
    ...page,
    name: page.name ?? ai.name,
    brand: page.brand ?? ai.brand,
    price: page.price ?? ai.price,
    currency: page.currency ?? ai.currency,
    material: page.material ?? ai.material,
    description: page.description ?? ai.description,
    blocked: false,
    source: 'ai',
  };
}

function hasDetails(p: ProductInfo) {
  return !!(p.name || p.brand || p.price || p.material || p.images.length);
}

// Lens matches a garment on a plain background best, so share what the card shows
// (the clean image when one is on). The file is fetched when the panel opens: iOS only
// allows navigator.share straight from a tap, with no await in between.
function useShareFile(url: string | undefined, active: boolean) {
  const [file, setFile] = useState<File | null>(null);
  useEffect(() => {
    if (!active || !url) return;
    let cancelled = false;
    fetch(url)
      .then((r) => (r.ok ? r.blob() : Promise.reject(new Error(String(r.status)))))
      .then((blob) => {
        if (cancelled) return;
        const type = blob.type || 'image/jpeg';
        const candidate = new File([blob], `item.${type.split('/')[1] || 'jpg'}`, { type });
        const nav = typeof navigator !== 'undefined' ? navigator : undefined;
        if (nav?.canShare?.({ files: [candidate] })) setFile(candidate);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [url, active]);
  return file;
}

export function ItemFindOnline({ item }: { item: Item }) {
  const t = useTranslations('wardrobe.findOnline');
  const describeError = useDescribeError();
  const aiEnabled = useProductAIEnabled();
  const [open, setOpen] = useState(false);
  const [link, setLink] = useState('');
  const [product, setProduct] = useState<ProductInfo | null>(null);
  const [showCandidates, setShowCandidates] = useState(true);
  // A read result lives in Redis for an hour; only take one the user asked for in this panel.
  const [awaitingRead, setAwaitingRead] = useState<string | null>(null);

  const lookupLink = useLookupLink(item.id);
  const startAI = useStartAILookup(item.id);
  const aiState = useAILookupState(item.id, open && aiEnabled);
  const shareFile = useShareFile(item.medium_url || item.image_url, open);

  const ai = aiState.data;
  const aiPending = ai?.status === 'pending' || startAI.isPending;

  // A finished "read" lookup fills in the product under review.
  useEffect(() => {
    if (ai?.status === 'ready' && ai.mode === 'read' && ai.product && ai.url === awaitingRead) {
      setProduct((current) => mergeProduct(current, ai.product as ProductInfo));
      setAwaitingRead(null);
    }
  }, [ai?.status, ai?.mode, ai?.product, ai?.url, awaitingRead]);

  const fail = (error: unknown) => toast.error(describeError(error, t('failed')));

  const runLink = (url: string) => {
    const trimmed = url.trim();
    if (!trimmed) return;
    setLink(trimmed);
    lookupLink.mutate(trimmed, { onSuccess: setProduct, onError: fail });
  };

  const paste = async () => {
    try {
      const text = await navigator.clipboard.readText();
      const match = text.match(/https?:\/\/\S+/);
      if (match) runLink(match[0]);
      else toast.error(t('noLinkInClipboard'));
    } catch {
      toast.error(t('noLinkInClipboard'));
    }
  };

  const share = () => {
    if (!shareFile) return;
    navigator.share({ files: [shareFile] }).catch(() => undefined);
  };

  const guess = () => {
    setShowCandidates(true);
    startAI.mutate({ mode: 'guess' }, { onError: fail });
  };

  const readWithAI = (url: string) => {
    setAwaitingRead(url);
    startAI.mutate({ mode: 'read', url }, { onError: fail });
  };

  if (!open) {
    return (
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="flex w-full items-center gap-3 rounded-lg border p-3 text-left transition-colors hover:bg-muted/50"
        data-testid="find-online-open"
      >
        <Globe className="h-5 w-5 shrink-0 text-muted-foreground" />
        <span className="min-w-0 flex-1">
          <span className="block text-sm font-medium">{t('title')}</span>
          <span className="block text-xs text-muted-foreground">{t('hint')}</span>
        </span>
        <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground" />
      </button>
    );
  }

  if (product) {
    return (
      <ReviewPanel
        item={item}
        product={product}
        aiEnabled={aiEnabled}
        aiReading={aiPending && ai?.mode === 'read'}
        aiError={ai?.status === 'failed' && ai.mode === 'read' && ai.url === product.url ? ai.error : null}
        onReadWithAI={() => readWithAI(product.url)}
        onBack={() => setProduct(null)}
        onDone={() => {
          setProduct(null);
          setOpen(false);
        }}
      />
    );
  }

  const candidates = ai?.mode === 'guess' && ai.status === 'ready' ? ai.candidates : [];

  return (
    <div className="space-y-3 rounded-lg border p-3" data-testid="find-online">
      <div className="flex items-center justify-between gap-2">
        <p className="text-sm font-medium">{t('title')}</p>
        <Button variant="ghost" size="sm" onClick={() => setOpen(false)}>
          {t('close')}
        </Button>
      </div>

      {shareFile && (
        <button
          type="button"
          onClick={share}
          className="flex w-full items-center gap-3 rounded-md border p-2.5 text-left hover:bg-muted/50"
          data-testid="find-online-lens"
        >
          <ScanSearch className="h-5 w-5 shrink-0 text-muted-foreground" />
          <span className="min-w-0">
            <span className="block text-sm font-medium">{t('lens')}</span>
            <span className="block text-xs text-muted-foreground">{t('lensHint')}</span>
          </span>
        </button>
      )}

      {aiEnabled && (
        <button
          type="button"
          onClick={guess}
          disabled={aiPending}
          className="flex w-full items-center gap-3 rounded-md border p-2.5 text-left hover:bg-muted/50 disabled:opacity-60"
          data-testid="find-online-guess"
        >
          {aiPending && ai?.mode !== 'read' ? (
            <Loader2 className="h-5 w-5 shrink-0 animate-spin text-muted-foreground" />
          ) : (
            <Sparkles className="h-5 w-5 shrink-0 text-muted-foreground" />
          )}
          <span className="min-w-0">
            <span className="block text-sm font-medium">
              {aiPending && ai?.mode !== 'read' ? t('searching') : t('guess')}
            </span>
            <span className="block text-xs text-muted-foreground">
              {aiPending && ai?.mode !== 'read' ? t('searchingHint') : t('guessHint')}
            </span>
          </span>
        </button>
      )}

      {ai?.mode === 'guess' && ai.status === 'failed' && (
        <p className="text-xs text-amber-600 dark:text-amber-400">{ai.error || t('failed')}</p>
      )}

      {ai?.mode === 'guess' && ai.status === 'ready' && showCandidates && (
        <div className="space-y-1.5" data-testid="find-online-candidates">
          <p className="text-xs font-medium text-muted-foreground">
            {candidates.length ? t('candidatesTitle') : t('noCandidates')}
          </p>
          {candidates.map((c) => (
            <button
              key={c.url}
              type="button"
              onClick={() => runLink(c.url)}
              disabled={lookupLink.isPending}
              className="flex w-full items-center gap-2 rounded-md border p-2 text-left hover:bg-muted/50 disabled:opacity-60"
            >
              <span className="min-w-0 flex-1">
                <span className="line-clamp-2 block text-sm">{c.title}</span>
                <span className="block truncate text-xs text-muted-foreground">
                  {[c.retailer || hostOf(c.url), c.price].filter(Boolean).join(' · ')}
                </span>
              </span>
              {lookupLink.isPending && link === c.url ? (
                <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
              ) : (
                <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground" />
              )}
            </button>
          ))}
        </div>
      )}

      <form
        className="space-y-1.5"
        onSubmit={(e) => {
          e.preventDefault();
          runLink(link);
        }}
      >
        <label className="text-xs font-medium text-muted-foreground" htmlFor={`find-link-${item.id}`}>
          {t('pasteLabel')}
        </label>
        <div className="flex gap-1.5">
          <Input
            id={`find-link-${item.id}`}
            type="url"
            inputMode="url"
            value={link}
            onChange={(e) => setLink(e.target.value)}
            className="min-w-0 flex-1"
          />
          <Button
            type="button"
            variant="outline"
            size="icon"
            onClick={paste}
            title={t('paste')}
            aria-label={t('paste')}
          >
            <ClipboardPaste className="h-4 w-4" />
          </Button>
          <Button type="submit" disabled={!link.trim() || lookupLink.isPending} data-testid="find-online-lookup">
            {lookupLink.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : t('lookUp')}
          </Button>
        </div>
      </form>
    </div>
  );
}

function hostOf(url: string) {
  try {
    return new URL(url).hostname.replace(/^www\./, '');
  } catch {
    return url;
  }
}

function ReviewPanel({
  item,
  product,
  aiEnabled,
  aiReading,
  aiError,
  onReadWithAI,
  onBack,
  onDone,
}: {
  item: Item;
  product: ProductInfo;
  aiEnabled: boolean;
  aiReading: boolean;
  aiError: string | null | undefined;
  onReadWithAI: () => void;
  onBack: () => void;
  onDone: () => void;
}) {
  const t = useTranslations('wardrobe.findOnline');
  const describeError = useDescribeError();
  const apply = useApplyLookup(item.id);
  const slots = Math.max(0, MAX_EXTRA_PHOTOS - (item.additional_images?.length || 0));

  const rows = useMemo(() => {
    const price = product.price ? [product.price, product.currency].filter(Boolean).join(' ') : null;
    const list: { field: Field; label: string; value: string | null; current?: string | null }[] = [
      { field: 'name', label: t('fields.name'), value: product.name, current: item.name },
      { field: 'brand', label: t('fields.brand'), value: product.brand, current: item.brand },
      {
        field: 'price',
        label: t('fields.price'),
        value: price,
        current: item.purchase_price != null ? String(item.purchase_price) : null,
      },
      { field: 'material', label: t('fields.material'), value: product.material },
      { field: 'link', label: t('fields.link'), value: hostOf(product.url), current: item.product_url },
    ];
    return list.filter((r) => r.value);
  }, [product, item, t]);

  const [picked, setPicked] = useState<Set<Field>>(new Set());
  const [photos, setPhotos] = useState<string[]>([]);
  const [display, setDisplay] = useState<string | null>(null);

  // Tick what fills a gap; leave filled fields alone unless the user opts in. Reset only
  // when a different page is under review (rows is rebuilt on every render).
  const reviewKey = `${product.url}|${rows.map((r) => r.field).join(',')}`;
  useEffect(() => {
    const defaults = new Set<Field>();
    for (const r of rows) {
      if (r.field === 'material') {
        if (!(item.notes || '').includes(product.material || '')) defaults.add('material');
      } else if (!r.current) {
        defaults.add(r.field);
      }
    }
    setPicked(defaults);
    setPhotos([]);
    setDisplay(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- reset per reviewed page only
  }, [reviewKey]);

  const toggle = (field: Field) =>
    setPicked((prev) => {
      const next = new Set(prev);
      if (next.has(field)) next.delete(field);
      else next.add(field);
      return next;
    });

  const togglePhoto = (url: string) =>
    setPhotos((prev) => {
      if (prev.includes(url)) return prev.filter((p) => p !== url);
      if (prev.length >= slots) {
        toast.error(t('photoLimit', { count: slots }));
        return prev;
      }
      return [...prev, url];
    });

  const renderBusy = item.render_status === 'pending';

  const submit = () => {
    const body: ApplyLookupRequest = {};
    if (picked.has('name')) body.name = product.name;
    if (picked.has('brand')) body.brand = product.brand;
    if (picked.has('price') && product.price) body.purchase_price = product.price;
    if (picked.has('link')) body.product_url = product.url;
    if (picked.has('material') && product.material) {
      const note = materialNote(product.material);
      body.notes = item.notes ? `${item.notes}\n${note}` : note;
    }
    if (photos.length) body.image_urls = photos;
    if (display) body.display_image_url = display;
    apply.mutate(body, {
      onSuccess: (data) => {
        toast.success(t('applied'));
        if (data.images_failed) toast.error(t('photosFailed', { count: data.images_failed }));
        onDone();
      },
      onError: (error) => toast.error(describeError(error, t('failed'))),
    });
  };

  const nothingPicked = picked.size === 0 && photos.length === 0 && !display;
  const empty = !hasDetails(product);
  const missingDetails = !product.brand || !product.price || !product.material;

  return (
    <div className="space-y-3 rounded-lg border p-3" data-testid="find-online-review">
      <div className="flex items-center gap-2">
        <Button variant="ghost" size="icon" onClick={onBack} aria-label={t('back')} title={t('back')}>
          <ArrowLeft className="h-4 w-4" />
        </Button>
        <a
          href={product.url}
          target="_blank"
          rel="noopener noreferrer"
          className="flex min-w-0 flex-1 items-center gap-1 text-sm font-medium hover:underline"
        >
          <span className="truncate">{product.name || hostOf(product.url)}</span>
          <ExternalLink className="h-3.5 w-3.5 shrink-0" />
        </a>
      </div>

      {(product.blocked || empty || (aiEnabled && missingDetails && product.source === 'page')) && (
        <div className="space-y-2 rounded-md bg-muted p-2.5 text-xs" data-testid="find-online-blocked">
          <p>{product.blocked || empty ? t('blocked') : t('missing')}</p>
          {aiEnabled &&
            (aiReading ? (
              <p className="flex items-center gap-2 text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" /> {t('readingAI')}
              </p>
            ) : (
              <Button size="sm" variant="outline" onClick={onReadWithAI} data-testid="find-online-read-ai">
                <Sparkles className="mr-1.5 h-4 w-4" /> {t('readWithAI')}
              </Button>
            ))}
          {aiError && <p className="text-amber-600 dark:text-amber-400">{aiError}</p>}
        </div>
      )}

      {rows.length > 0 && (
        <div className="space-y-1.5">
          {rows.map((r) => (
            <label key={r.field} className="flex cursor-pointer items-start gap-2.5 rounded-md p-1.5 hover:bg-muted/50">
              <Checkbox
                checked={picked.has(r.field)}
                onCheckedChange={() => toggle(r.field)}
                className="mt-0.5"
                aria-label={r.label}
              />
              <span className="min-w-0 flex-1 text-sm">
                <span className="block text-xs text-muted-foreground">{r.label}</span>
                <span className="block break-words">{r.value}</span>
                {r.current && r.field !== 'link' && (
                  <span className="block text-xs text-muted-foreground">
                    {t('current', { value: r.current })}
                  </span>
                )}
              </span>
            </label>
          ))}
        </div>
      )}

      {product.images.length > 0 && (
        <div className="space-y-1.5">
          <p className="text-xs text-muted-foreground">
            {slots > 0 ? t('photosHint', { count: slots }) : t('photosDisplayOnly')}
          </p>
          <div className="grid grid-cols-3 gap-1.5">
            {product.images.map((src) => {
              const selected = photos.includes(src);
              const isDisplay = display === src;
              return (
                <div key={src} className="relative">
                  <button
                    type="button"
                    onClick={() => slots > 0 && togglePhoto(src)}
                    className={`block aspect-square w-full overflow-hidden rounded-md border-2 bg-muted ${
                      selected ? 'border-primary' : 'border-transparent'
                    }`}
                    aria-pressed={selected}
                    aria-label={t('addPhoto')}
                  >
                    {/* eslint-disable-next-line @next/next/no-img-element -- remote product photo */}
                    <img src={src} alt="" referrerPolicy="no-referrer" loading="lazy" className="h-full w-full object-cover" />
                    {selected && (
                      <span className="absolute left-1 top-1 rounded-full bg-primary p-0.5 text-primary-foreground">
                        <Check className="h-3 w-3" />
                      </span>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() => setDisplay(isDisplay ? null : src)}
                    disabled={renderBusy}
                    className={`absolute bottom-1 right-1 rounded-full p-1 shadow ${
                      isDisplay ? 'bg-amber-400 text-black' : 'bg-background/90 text-muted-foreground'
                    } disabled:opacity-50`}
                    aria-pressed={isDisplay}
                    aria-label={t('useAsDisplay')}
                    title={t('useAsDisplay')}
                  >
                    <Star className="h-3.5 w-3.5" fill={isDisplay ? 'currentColor' : 'none'} />
                  </button>
                </div>
              );
            })}
          </div>
          <p className="text-xs text-muted-foreground">
            {renderBusy ? t('displayBusy') : t('displayHint')}
          </p>
        </div>
      )}

      <Button
        className="w-full"
        onClick={submit}
        disabled={nothingPicked || apply.isPending}
        data-testid="find-online-apply"
      >
        {apply.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}
        {t('apply')}
      </Button>
    </div>
  );
}
