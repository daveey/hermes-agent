/**
 * What a right-click landed on, resolved from the DOM.
 *
 * One resolver so every surface agrees on ownership. Order encodes priority:
 * an editable wins over the link wrapping it (the caret is where the user is
 * working), a link wins over the image inside it for the LINK section — the
 * image section still appears because the target carries both.
 */

import { captureComposerMenuTarget, type ComposerMenuTarget } from './composer-menu'

export interface ContextMenuDomTarget {
  /** Set only when the click landed in a composer: what the composer
   *  context-menu area may see and act on (see `composer-menu.ts`). */
  composer: ComposerMenuTarget | null
  /** The enclosing dialog content node, when the click landed inside one. */
  dialogPortalContainer: HTMLElement | null
  /** The clicked editable, when the click landed in one. */
  editable: HTMLElement | null
  /** `href` of the enclosing anchor, as written (never absolutized). */
  linkUrl: string
  /** Source URL of the clicked image, when the click landed on one. */
  imageUrl: string
  /** True when the click landed on an `<img>` (imageUrl may still be empty
   *  for a broken image; Copy image works through coordinates either way). */
  onImage: boolean
  /** Outermost enclosing `[data-selectable-text="true"]` surface, when the
   *  click landed inside one (so Select all stays scoped to that card/panel). */
  selectableContainer: HTMLElement | null
  /** The live selection's text at the moment of the click. */
  selectionText: string
}

/** Form fields and `contenteditable` hosts. Mirrors the keybind helper, but
 *  returns the element so the menu can act on it. */
export function editableFrom(element: Element | null): HTMLElement | null {
  if (!element) {
    return null
  }

  if (element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement) {
    return element.disabled || element.readOnly ? null : element
  }

  const host = element.closest('[contenteditable]')

  return host instanceof HTMLElement && host.isContentEditable ? host : null
}

/** Form controls (including readOnly inputs/textareas) and `contenteditable`
 *  hosts that own their own native text selection and Select All chord. */
export function ownsNativeSelection(element: Element | null): boolean {
  if (!element) {
    return false
  }

  if (
    element instanceof HTMLInputElement ||
    element instanceof HTMLTextAreaElement ||
    element instanceof HTMLSelectElement
  ) {
    return true
  }

  return Boolean(editableFrom(element))
}

/** Outermost `[data-selectable-text="true"]` ancestor so nested selectable
 *  blocks inside one card or panel select the whole card/panel on Select all. */
export function selectableContainerFrom(element: Element | null): HTMLElement | null {
  let current = element?.closest('[data-selectable-text="true"]') ?? null
  let outermost: HTMLElement | null = current instanceof HTMLElement ? current : null

  while (current?.parentElement) {
    const parent = current.parentElement.closest('[data-selectable-text="true"]')

    if (!(parent instanceof HTMLElement)) {
      break
    }

    outermost = parent
    current = parent
  }

  return outermost
}

/** Select all DOM contents of `container` in the renderer without escaping to
 *  the whole frame. */
export function selectNodeContentsInRenderer(container: HTMLElement | null): boolean {
  if (!container) {
    return false
  }

  const selection = window.getSelection()

  if (!selection) {
    return false
  }

  const range = document.createRange()

  range.selectNodeContents(container)
  selection.removeAllRanges()
  selection.addRange(range)

  return true
}

function nonEmptySelectable(container: HTMLElement | null): HTMLElement | null {
  return container && (container.textContent ?? '').trim().length > 0 ? container : null
}

function outermostSelectableRoots(root: Element): HTMLElement[] {
  return Array.from(root.querySelectorAll<HTMLElement>('[data-selectable-text="true"]')).filter(
    element => selectableContainerFrom(element) === element
  )
}

function selectableFromActiveWrapper(active: Element | null): HTMLElement | null {
  if (!active || active === document.body || active === document.documentElement) {
    return null
  }

  const direct = selectableContainerFrom(active)

  if (direct) {
    return direct
  }

  const roots = outermostSelectableRoots(active)

  if (roots.length === 1) {
    return roots[0] ?? null
  }

  return roots.length > 1 && active instanceof HTMLElement ? active : null
}

function activeAllowsSelectionAnchor(active: Element | null, anchorEl: Element | null): boolean {
  if (!anchorEl) {
    return false
  }

  return !active || active === document.body || active === document.documentElement || active.contains(anchorEl)
}

function isModAShortcut(event: KeyboardEvent): boolean {
  return (
    !event.defaultPrevented &&
    (event.metaKey || event.ctrlKey) &&
    !event.altKey &&
    !event.shiftKey &&
    event.key.toLowerCase() === 'a'
  )
}

function isOwnedInputOrTerminal(element: Element | null, isTerminal: (el: Element | null) => unknown): boolean {
  return Boolean(element && (ownsNativeSelection(element) || isTerminal(element)))
}

/** Handle Mod+A when focus or selection sits inside a `[data-selectable-text="true"]` surface. */
export function handleScopedSelectAllKeyDown(
  event: KeyboardEvent,
  isTerminal: (element: Element | null) => unknown
): void {
  if (!isModAShortcut(event)) {
    return
  }

  const fromTarget = event.target instanceof Element ? event.target : null
  const active = document.activeElement instanceof Element ? document.activeElement : null

  if (isOwnedInputOrTerminal(fromTarget, isTerminal) || isOwnedInputOrTerminal(active, isTerminal)) {
    return
  }

  const selAnchor = window.getSelection()?.anchorNode
  const anchorEl = selAnchor instanceof Element ? selAnchor : (selAnchor?.parentElement ?? null)
  const scopedAnchor = activeAllowsSelectionAnchor(active, anchorEl) ? selectableContainerFrom(anchorEl) : null

  const scope = nonEmptySelectable(
    selectableContainerFrom(fromTarget) ?? scopedAnchor ?? selectableFromActiveWrapper(active)
  )

  if (scope && selectNodeContentsInRenderer(scope)) {
    event.preventDefault()
  }
}

/** True when `selectionText` is non-empty and at least one live range intersects `element`. */
export function selectionIntersectsTarget(element: Element | null, selectionText: string): boolean {
  const selection = window.getSelection()

  if (!selectionText || !element || !selection) {
    return false
  }

  return Array.from({ length: selection.rangeCount }, (_, index) => selection.getRangeAt(index)).some(range =>
    range.intersectsNode(element)
  )
}

export function resolveDomTarget(element: Element | null): ContextMenuDomTarget {
  const anchor = element?.closest('a[href]')
  const dialogContent = element?.closest('[data-slot="dialog-content"]')
  const image = element?.closest('img')
  const linkUrl = anchor?.getAttribute('href')?.trim() ?? ''
  const editable = editableFrom(element)

  const selectableContainer = ownsNativeSelection(element)
    ? null
    : nonEmptySelectable(selectableContainerFrom(element))

  return {
    composer: captureComposerMenuTarget(editable),
    dialogPortalContainer: dialogContent instanceof HTMLElement ? dialogContent : null,
    editable,
    // A placeholder anchor is not a link the menu can act on.
    linkUrl: linkUrl === '#' ? '' : linkUrl,
    imageUrl: image instanceof HTMLImageElement ? image.currentSrc || image.src : '',
    onImage: Boolean(image),
    selectableContainer,
    selectionText: window.getSelection()?.toString().trim() ?? ''
  }
}

/** True when `url` is something the in-app browser can render. */
export function isWebUrl(url: string): boolean {
  return /^https?:\/\//i.test(url)
}
