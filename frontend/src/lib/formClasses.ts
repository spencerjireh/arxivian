// Shared form control classes (native select / input) for the warm stone theme.

export const selectClass =
  'px-3 py-2 text-sm text-stone-800 bg-white border border-stone-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-stone-200 focus:border-stone-300 transition-colors duration-150'

/** A link or button inside the dock pill; `current` marks the page the reader is on. */
export function dockItemClass(
  state: 'idle' | 'on' | 'current' | 'accent' | 'accent-on' = 'idle'
): string {
  const base =
    'inline-flex items-center gap-2 rounded-full px-2.5 py-2 text-sm sm:px-3 whitespace-nowrap transition-colors duration-150'
  if (state === 'current') return `${base} bg-stone-900 font-medium text-white`
  if (state === 'accent') return `${base} bg-amber-600 font-medium text-white hover:bg-amber-700`
  if (state === 'accent-on') return `${base} bg-amber-100 font-medium text-amber-800`
  if (state === 'on') return `${base} bg-stone-200 font-medium text-stone-900`
  return `${base} text-stone-600 hover:bg-stone-100 hover:text-stone-900`
}
