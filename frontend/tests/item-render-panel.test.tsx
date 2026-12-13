import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ItemRenderPanel } from '@/components/item-render-panel'
import { api } from '@/lib/api'
import { queryKeys } from '@/lib/hooks/query-keys'
import type { Item, ItemListResponse } from '@/lib/types'

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  setAccessToken: vi.fn(),
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock('sonner', () => ({ toast }))

const base = {
  id: 'i1',
  type: 't-shirt',
  status: 'ready',
  tags: { colors: [] },
  images: [],
  image_url: '/photo.jpg',
  thumbnail_url: '/photo_t.jpg',
} as unknown as Item

function setup(item: Item, renderEnabled = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(queryKeys.features, { background_removal: false, max_upload_size_mb: 20, render: renderEnabled })
  client.setQueryData([...queryKeys.items.all, 'list'], { items: [item], total: 1 } as unknown as ItemListResponse)
  render(
    <QueryClientProvider client={client}>
      <ItemRenderPanel item={item} />
    </QueryClientProvider>,
  )
  return client
}

beforeEach(() => vi.clearAllMocks())

describe('ItemRenderPanel', () => {
  it('is hidden when renders are not set up and there is no render', () => {
    setup(base, false)
    expect(screen.queryByTestId('render-create')).not.toBeInTheDocument()
  })

  it('queues a render and puts the returned item in the list cache', async () => {
    const pending = { ...base, render_status: 'pending' } as Item
    vi.mocked(api.post).mockResolvedValue(pending)
    const client = setup(base)
    fireEvent.click(screen.getByTestId('render-create'))
    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/items/i1/render'))
    await waitFor(() => {
      const list = client.getQueryData<ItemListResponse>([...queryKeys.items.all, 'list'])
      expect(list?.items[0].render_status).toBe('pending')
    })
  })

  it('shows progress while pending and polls the item', async () => {
    vi.mocked(api.get).mockResolvedValue({ ...base, render_status: 'pending' })
    setup({ ...base, render_status: 'pending' } as Item)
    expect(screen.getByTestId('render-pending')).toBeInTheDocument()
    await waitFor(() => expect(api.get).toHaveBeenCalledWith('/items/i1'))
  })

  it('shows the reason and a retry after a failure', () => {
    setup({ ...base, render_status: 'failed', render_error: 'Codex usage limit reached: try again at 2:34 AM' } as Item)
    expect(screen.getByTestId('render-failed')).toHaveTextContent('2:34 AM')
    expect(screen.getByTestId('render-create')).toHaveTextContent('retry')
  })

  it('toggles between photo and render when one is ready', async () => {
    vi.mocked(api.patch).mockResolvedValue({ ...base, render_status: 'ready', show_render: false })
    setup({ ...base, render_status: 'ready', show_render: true } as Item)
    const photo = screen.getByRole('button', { name: 'photo' })
    expect(screen.getByRole('button', { name: 'aiRender' })).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(photo)
    await waitFor(() => expect(api.patch).toHaveBeenCalledWith('/items/i1/render/display', { show: false }))
  })

  it('keeps a ready render switchable even if renders were turned off later', () => {
    setup({ ...base, render_status: 'ready', show_render: true } as Item, false)
    expect(screen.getByTestId('render-ready')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'redo' })).not.toBeInTheDocument()
  })
})
