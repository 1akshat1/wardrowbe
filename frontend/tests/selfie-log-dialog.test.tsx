import { QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { SelfieLogDialog } from '@/components/selfie-log-dialog'
import { api } from '@/lib/api'
import { buildConfirmBody, initialChoice, type SelfieAnalysis } from '@/lib/hooks/use-selfie'
import { createQueryClient } from '@/lib/query-client'

vi.mock('@/lib/api', async () => ({
  ...(await vi.importActual('@/lib/api')),
  api: { get: vi.fn(), post: vi.fn() },
  setAccessToken: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock('sonner', () => ({ toast }))
vi.mock('next-intl', () => ({
  useLocale: () => 'en',
  useTranslations: () => {
    const t = (key: string) => key
    t.has = () => false
    return t
  },
}))

const box = { left: 0.2, top: 0.1, width: 0.4, height: 0.3 }

const analysis: SelfieAnalysis = {
  selfie_id: 'selfie-1',
  image_url: '/api/v1/images/u/selfie.jpg',
  garments: [
    {
      ...box,
      type: 'shirt',
      colors: ['navy'],
      proposal: 'match',
      match_item_id: 'shirt-1',
      confidence: 0.9,
      candidates: [
        { id: 'shirt-1', type: 'shirt', name: 'Navy oxford', colors: ['navy'], thumbnail_url: '/t1.jpg' },
        { id: 'shirt-2', type: 'shirt', name: 'Navy tee', colors: ['navy'], thumbnail_url: '/t2.jpg' },
      ],
    },
    { ...box, top: 0.5, type: 'jeans', colors: [], proposal: 'new', match_item_id: null, confidence: 0, candidates: [] },
    { ...box, type: 'unknown', colors: [], proposal: 'skip', match_item_id: null, confidence: 0, candidates: [] },
  ],
}

describe('selfie choices', () => {
  it('starts from the proposal of each garment', () => {
    expect(analysis.garments.map(initialChoice)).toEqual([
      { kind: 'item', itemId: 'shirt-1' },
      { kind: 'new' },
      { kind: 'skip' },
    ])
  })

  it('sends matched ids once, boxes for new garments, and nothing for skipped ones', () => {
    const body = buildConfirmBody(analysis, [
      { kind: 'item', itemId: 'shirt-1' },
      { kind: 'new' },
      { kind: 'item', itemId: 'shirt-1' },
    ])
    expect(body).toEqual({
      selfie_id: 'selfie-1',
      item_ids: ['shirt-1'],
      new_garments: [{ ...box, top: 0.5, type: 'jeans' }],
    })
  })
})

describe('SelfieLogDialog', () => {
  const fetchMock = vi.fn()

  beforeEach(() => {
    vi.mocked(api.post).mockReset()
    toast.success.mockReset()
    toast.error.mockReset()
    fetchMock.mockReset()
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => vi.unstubAllGlobals())

  function renderDialog() {
    const onClose = vi.fn()
    render(
      <QueryClientProvider client={createQueryClient(() => 'error')}>
        <SelfieLogDialog open onClose={onClose} />
      </QueryClientProvider>,
    )
    return { onClose }
  }

  async function upload() {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(analysis), { status: 200 }))
    const file = new File(['x'], 'me.jpg', { type: 'image/jpeg' })
    fireEvent.change(screen.getByTestId('selfie-input'), { target: { files: [file] } })
    await screen.findByTestId('selfie-garment-1')
  }

  it('uploads the selfie, lets the user correct choices, and logs the outfit', async () => {
    const { onClose } = renderDialog()
    await upload()

    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/v1/selfie/analyze')
    expect((init.body as FormData).get('image')).toBeInstanceOf(File)
    expect(screen.getByRole('button', { name: 'pickItem' , pressed: true })).toBeInTheDocument()

    // The model picked the oxford; the user says it was the tee, and skips the jeans.
    const [, tee] = screen.getAllByRole('button', { name: 'pickItem' })
    fireEvent.click(tee)
    const garment2 = screen.getByTestId('selfie-garment-2')
    fireEvent.click(garment2.querySelectorAll('button')[1])

    vi.mocked(api.post).mockResolvedValueOnce({ outfit_id: 'o1', item_ids: ['shirt-2'], new_item_ids: [] })
    fireEvent.click(screen.getByRole('button', { name: 'confirm' }))

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/selfie/confirm', {
        selfie_id: 'selfie-1',
        item_ids: ['shirt-2'],
        new_garments: [],
      }),
    )
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(toast.success).toHaveBeenCalledWith('logged')
  })

  it('disables logging when every garment is skipped', async () => {
    renderDialog()
    await upload()
    for (const n of [1, 2]) {
      const buttons = screen.getByTestId(`selfie-garment-${n}`).querySelectorAll('button')
      fireEvent.click(buttons[buttons.length - 1])
    }
    expect(screen.getByRole('button', { name: 'confirm' })).toBeDisabled()
  })

  it('shows an error when the photo cannot be analyzed', async () => {
    renderDialog()
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: 'down', error_code: 'AI_UNREACHABLE' }), { status: 502 }),
    )
    fireEvent.change(screen.getByTestId('selfie-input'), {
      target: { files: [new File(['x'], 'me.jpg', { type: 'image/jpeg' })] },
    })
    expect(await screen.findByText('errors.aiUnreachable')).toBeInTheDocument()
  })
})
