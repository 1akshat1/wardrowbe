import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ItemFindOnline } from '@/components/item-find-online'
import { api } from '@/lib/api'
import { queryKeys } from '@/lib/hooks/query-keys'
import type { Item } from '@/lib/types'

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
  name: 'My tee',
  tags: { colors: [] },
  additional_images: [],
  image_url: '/photo.jpg',
  medium_url: '/photo_m.jpg',
} as unknown as Item

const product = {
  url: 'https://shop.test/p',
  name: 'Organic Crew Tee',
  brand: 'Everlane',
  price: '30.00',
  currency: 'USD',
  material: '100% cotton',
  description: null,
  images: ['https://cdn.shop.test/a.jpg', 'https://cdn.shop.test/b.jpg'],
  blocked: false,
  source: 'page',
}

function setup(item: Item, productAI = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(queryKeys.features, {
    background_removal: false,
    max_upload_size_mb: 20,
    product_ai: productAI,
  })
  render(
    <QueryClientProvider client={client}>
      <ItemFindOnline item={item} />
    </QueryClientProvider>,
  )
  return client
}

function open() {
  fireEvent.click(screen.getByTestId('find-online-open'))
}

function lookUp(url: string) {
  fireEvent.change(screen.getByRole('textbox'), { target: { value: url } })
  fireEvent.click(screen.getByTestId('find-online-lookup'))
}

beforeEach(() => {
  vi.clearAllMocks()
  global.fetch = vi.fn().mockRejectedValue(new Error('offline')) as unknown as typeof fetch
  vi.mocked(api.get).mockResolvedValue({ status: 'none', candidates: [] })
})

describe('ItemFindOnline', () => {
  it('starts collapsed and hides AI search when the bridge is not set up', () => {
    setup(base, false)
    expect(screen.queryByTestId('find-online')).not.toBeInTheDocument()
    open()
    expect(screen.getByTestId('find-online')).toBeInTheDocument()
    expect(screen.queryByTestId('find-online-guess')).not.toBeInTheDocument()
    expect(api.get).not.toHaveBeenCalled()
  })

  it('reviews a pasted link and saves only the ticked gaps', async () => {
    vi.mocked(api.post).mockImplementation(async (path: string) => {
      if (path.endsWith('/lookup/link')) return product
      return { item: { ...base, brand: 'Everlane' }, images_added: 1, images_failed: 0, display_set: true }
    })
    setup(base)
    open()
    lookUp('https://shop.test/p')
    await waitFor(() => expect(screen.getByTestId('find-online-review')).toBeInTheDocument())
    expect(api.post).toHaveBeenCalledWith('/items/i1/lookup/link', { url: 'https://shop.test/p' })

    // The item already has a name, so it starts unticked; brand, price, material, link fill gaps.
    expect(screen.getByRole('checkbox', { name: 'fields.name' })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'fields.brand' })).toBeChecked()

    const photoButtons = screen.getAllByRole('button', { name: 'addPhoto' })
    fireEvent.click(photoButtons[0])
    fireEvent.click(screen.getAllByRole('button', { name: 'useAsDisplay' })[0])
    fireEvent.click(screen.getByTestId('find-online-apply'))

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/items/i1/lookup/apply', {
        brand: 'Everlane',
        purchase_price: '30.00',
        product_url: 'https://shop.test/p',
        notes: 'Material: 100% cotton',
        image_urls: ['https://cdn.shop.test/a.jpg'],
        display_image_url: 'https://cdn.shop.test/a.jpg',
      }),
    )
    await waitFor(() => expect(toast.success).toHaveBeenCalled())
  })

  it('offers AI reading when the site blocks the app', async () => {
    vi.mocked(api.post).mockImplementation(async (path: string) => {
      if (path.endsWith('/lookup/link'))
        return { ...product, name: null, brand: null, price: null, material: null, images: [], blocked: true }
      return { status: 'pending', mode: 'read', url: product.url, candidates: [] }
    })
    setup(base)
    open()
    lookUp('https://shop.test/p')
    await waitFor(() => expect(screen.getByTestId('find-online-blocked')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('find-online-read-ai'))
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/items/i1/lookup/ai', { mode: 'read', url: 'https://shop.test/p' }),
    )
  })

  it('does not reopen an old AI read when the panel opens again', async () => {
    vi.mocked(api.get).mockResolvedValue({
      status: 'ready',
      mode: 'read',
      url: 'https://shop.test/p',
      candidates: [],
      product: { ...product, images: [], source: 'ai' },
    })
    setup(base)
    open()
    await waitFor(() => expect(api.get).toHaveBeenCalled())
    expect(screen.queryByTestId('find-online-review')).not.toBeInTheDocument()
    expect(screen.getByTestId('find-online')).toBeInTheDocument()
  })

  it('lists AI guesses and imports the one tapped', async () => {
    vi.mocked(api.get).mockResolvedValue({
      status: 'ready',
      mode: 'guess',
      candidates: [{ title: 'AIRism Tee', url: 'https://uniqlo.test/p', retailer: 'Uniqlo', price: '$19.90' }],
    })
    vi.mocked(api.post).mockResolvedValue(product)
    setup(base)
    open()
    await waitFor(() => expect(screen.getByTestId('find-online-candidates')).toHaveTextContent('AIRism Tee'))
    fireEvent.click(screen.getByText('AIRism Tee'))
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/items/i1/lookup/link', { url: 'https://uniqlo.test/p' }),
    )
  })

  it('shows the Lens button only when the photo can be shared', async () => {
    const blob = new Blob(['x'], { type: 'image/jpeg' })
    global.fetch = vi.fn().mockResolvedValue({ ok: true, blob: async () => blob }) as unknown as typeof fetch
    const share = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { canShare: () => true, share })
    setup(base)
    open()
    await waitFor(() => expect(screen.getByTestId('find-online-lens')).toBeInTheDocument())
    expect(global.fetch).toHaveBeenCalledWith('/photo_m.jpg')
    fireEvent.click(screen.getByTestId('find-online-lens'))
    expect(share).toHaveBeenCalledWith({ files: [expect.any(File)] })
  })
})
