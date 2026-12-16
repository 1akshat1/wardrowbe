import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { BulkActionToolbar, type BulkSelection } from '@/components/bulk-action-toolbar'

function renderToolbar(selection: BulkSelection, totalItems: number, pageItems: number) {
  render(
    <BulkActionToolbar
      selection={selection}
      totalItems={totalItems}
      pageItems={pageItems}
      onSelectAll={vi.fn()}
      onSelectAllMatching={vi.fn()}
      onClear={vi.fn()}
      onDelete={vi.fn()}
      variant="outfits"
    />,
  )
}

const ids = (n: number) => new Set(Array.from({ length: n }, (_, i) => `o${i}`))
const none = new Set<string>()

describe('BulkActionToolbar select-all label', () => {
  it.each([
    ['every loaded row of a longer list', { mode: 'some', selectedIds: ids(20), excludedIds: none }, 50, 20, 'selectAll', true],
    ['every row when everything is loaded', { mode: 'some', selectedIds: ids(20), excludedIds: none }, 20, 20, 'bulkActions.all', false],
    ['all matching', { mode: 'all', selectedIds: none, excludedIds: none }, 50, 20, 'bulkActions.all', false],
    ['all matching but one', { mode: 'all', selectedIds: none, excludedIds: ids(1) }, 50, 20, 'selectAll', false],
  ] as const)('with %s selected', (_, selection, total, page, label, offersMatching) => {
    renderToolbar(selection as BulkSelection, total, page)

    expect(screen.getByText(label)).toBeInTheDocument()
    expect(screen.queryByText('bulkActions.selectAllMatching') !== null).toBe(offersMatching)
  })
})

describe('BulkActionToolbar create clean images', () => {
  const selection: BulkSelection = { mode: 'some', selectedIds: ids(3), excludedIds: none }
  const renderWith = (onCreateRenders?: () => void) =>
    render(
      <BulkActionToolbar
        selection={selection}
        totalItems={10}
        pageItems={10}
        onSelectAll={vi.fn()}
        onSelectAllMatching={vi.fn()}
        onClear={vi.fn()}
        onDelete={vi.fn()}
        onCreateRenders={onCreateRenders}
      />,
    )

  it('is hidden when renders are not set up', () => {
    renderWith(undefined)
    expect(screen.queryByTestId('bulk-create-renders')).toBeNull()
  })

  it('asks before queueing, then queues', async () => {
    const onCreateRenders = vi.fn()
    renderWith(onCreateRenders)
    fireEvent.click(screen.getByTestId('bulk-create-renders'))
    expect(onCreateRenders).not.toHaveBeenCalled()
    expect(await screen.findByText('bulkActions.createRendersConfirmDescription')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'bulkActions.createRenders' }))
    expect(onCreateRenders).toHaveBeenCalledTimes(1)
  })
})
