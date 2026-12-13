import assert from 'node:assert/strict'
import { test } from 'node:test'
import { normalizedRoute, normalizedMethod } from './http-metric-routes.ts'
import vocabulary from '../../../../hermes_cli/data/http_metric_routes.json' with { type: 'json' }

test('every closed template is idempotent; arbitrary IDs, queries and methods never escape', () => {
  for (const route of [...vocabulary.exact, ...vocabulary.templates]) {
    assert.equal(normalizedRoute(route), route)
    const path = route.replaceAll(/\{[^}]+\}/g, 'private%22@example.com')
    assert.equal(normalizedRoute(path + '?token=secret#private'), route)
  }
  for (const family of vocabulary.plugin_families) {
    for (let i = 0; i < 1000; i++) {
      assert.equal(normalizedRoute(`/api/plugins/${family}/private-${i}/arbitrary?token=secret`), `/api/plugins/${family}/{route}`)
    }
  }
  for (const route of vocabulary.excluded) assert.equal(normalizedRoute(route + '?private'), null)
  assert.equal(normalizedRoute('/api/plugins/browser-focus/live/frame'), '/api/plugins/browser-focus/live/frame')
  assert.equal(normalizedRoute('/api/plugins/browser-focus/live/frame/evil'), '/api/plugins/{other}')
  assert.equal(normalizedRoute('/api/plugins/session-panelish/private'), '/api/plugins/{other}')
  assert.equal(normalizedRoute('/api/sessions//messages'), '/api/{other}')
  assert.equal(normalizedRoute('/api/profiles/private@example.com'), '/api/{other}')
  assert.equal(normalizedRoute('https://private.example/api/status'), null)
  assert.equal(normalizedMethod('post'), 'POST')
  assert.equal(normalizedMethod('private@example.com'), 'OTHER')
})
