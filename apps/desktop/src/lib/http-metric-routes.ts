import vocabulary from '../../../../hermes_cli/data/http_metric_routes.json' with { type: 'json' }

/** Same data-only closed vocabulary and matching order as observability/routes.py. */
export function normalizedRoute(input: string): string | null {
  const path = input.split('?')[0]!.split('#')[0]!.replace(/\/+$/, '')

  if (vocabulary.excluded.includes(path) || !path.startsWith('/api/')) {return null}

  for (const route of vocabulary.exact) {
    if (path === route) {return route}
  }

  const parts = path.split('/')

  for (const route of vocabulary.templates) {
    const template = route.split('/')

    if (parts.length === template.length && template.every((label, i) =>
      parts[i] === label || (label.startsWith('{') && Boolean(parts[i])))) {return route}
  }

  for (const family of vocabulary.plugin_families) {
    const prefix = `/api/plugins/${family}`

    if (path === prefix || path.startsWith(prefix + '/')) {return prefix + '/{route}'}
  }

  return path === '/api/plugins' || path.startsWith('/api/plugins/') ? '/api/plugins/{other}' : '/api/{other}'
}

export function normalizedMethod(method: string): string {
  const upper = method.toUpperCase()

  return vocabulary.methods.includes(upper) ? upper : 'OTHER'
}
