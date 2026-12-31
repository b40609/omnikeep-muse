// Local contract test. No Muse session, external requests, deployment or real credentials.
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { dirname, join, resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { pathToFileURL } from 'node:url'
import { readFileSync } from 'node:fs'

const root = resolve(process.argv[2])
const load = createRequire(join(root, 'package.json'))
const { createClient } = load('@libsql/client')
const { drizzle } = load('drizzle-orm/libsql')
const { migrate } = load('drizzle-orm/libsql/migrator')
const { Actions } = await import(pathToFileURL(join(root, 'server/src/actions.ts')).href)
const { z } = await import(pathToFileURL(Bun.resolveSync('@hatch/space-sdk', root)).href)
const schemas = JSON.parse(readFileSync(process.argv[3], 'utf8'))
assert.deepEqual(Object.keys(Actions).sort(), Object.keys(schemas).sort())
const db = drizzle(createClient({ url: ':memory:' }))
for (let pass = 0; pass < 2; pass++) await migrate(db, { migrationsFolder: join(root, 'drizzle') })

const blobs = new Map()
let requests = 0
globalThis.fetch = async () => { requests++; throw Error('offline') }
const ctx = {
  db: () => db, invalidateQueries() {},
  blobs: {
    async put(key, bytes) { blobs.set(key, bytes) },
    async getUrl(key) { assert.ok(blobs.has(key)); return 'https://asset.invalid/' + key },
  },
  tool: { async web_search() { return { content: { results: [
    { title: 'synthetic', url: 'https://example.invalid/two', snippet: 'offline', is_index_page: false },
  ] } } } },
  inference: { async complete() { throw Error('offline') } },
}
const called = new Set()
const observed = new Set()
function observe(key, value) {
  if (Array.isArray(value)) {
    for (const entry of value) observe(key + '/items', entry)
  } else if (value !== null && typeof value === 'object') {
    for (const [name, entry] of Object.entries(value)) {
      const field = key + '/properties/' + name
      observed.add(field)
      observe(field, entry)
    }
  }
}
async function call(name, args = {}) {
  const spec = Actions[name]
  const result = spec.response.parse(await spec.handler(ctx, spec.request.parse(args)))
  observe(name + ',request,', args)
  observe(name + ',response,', result)
  called.add(name)
  return result
}
for (const [name, spec] of Object.entries(Actions)) {
  assert.deepEqual(z.toJSONSchema(spec.request, { io: 'input' }), schemas[name].request)
  assert.deepEqual(z.toJSONSchema(spec.response, { io: 'output' }), schemas[name].response)
  assert.equal(spec.request.safeParse(null).success, false)
}
const initial = await call('getState')
assert.deepEqual(initial.items, [])
assert.equal(initial.pendingSync, 0)
assert.deepEqual(await call('listSyncQueue'), { ops: [] })
assert.equal(JSON.parse(initial.themes).length, 5)
assert.equal(JSON.parse(JSON.parse(initial.prefs)['omnikeep-fields-v1']).fields.length, 4)
await call('savePrefs', { prefs: initial.prefs })
assert.equal((await call('getState')).pendingSync, 0)
assert.equal(blobs.size, 0)
if (process.argv[4] === '--stdio') {
  for await (const line of createInterface({ input: process.stdin })) {
    const { action, args } = JSON.parse(line)
    assert.ok(Object.hasOwn(Actions, action))
    console.log(JSON.stringify({ data: await call(action, args) }))
  }
  process.exit(0)
}

const { item } = await call('addItem', { text: 'local note' })
const { itemId } = await call('addClientItem', { title: 'test', url: null, summary: '', tags: [], source: 'test' })
await call('mutateItem', { itemId, op: 'star' })
await call('editTags', { itemId, tags: ['one', 'ONE'] })
const imported = { title: 'note', itemId: 'n', summary: 'test', tags: [], url: null, createdAtMs: 1 }
assert.equal((await call('importItems', { items: [imported] })).inserted, 1)
const deck = { items: [{ title: 'deck', url: 'https://example.invalid/one', itemId: 'd',
  summary: 'test', tags: ['a'], theme: 'test', coverUrl: null }] }
assert.equal((await call('importDeck', deck)).inserted, 1)
const read = async id => (await call('getState')).items.find(i => i.itemId === id)
assert.equal((await read('d')).lifecycle, 'deck')
for (const [patch, expected] of [[{ interested: true }, 'active'], [{ deckAct: 'undo' }, 'deck'],
  [{ deckAct: 'nope' }, 'deleted']]) {
  await call('applyClientPatch', { itemId: 'd', patch })
  assert.equal((await read('d')).lifecycle, expected)
}
assert.equal((await read(itemId)).starred, true)
assert.deepEqual((await read(itemId)).tags, ['one'])
await call('applyClientPatch', { itemId, patch: {
  archived: false, deleted: false, snoozedUntilMs: null, starred: false, tags: ['two'], unread: false,
} })
assert.equal((await read(itemId)).readState, 'read')
await call('bulkDelete', { itemIds: [item.itemId] })
assert.equal((await read(item.itemId)).lifecycle, 'deleted')
await call('savePrefs', { prefs: '{}' })
await call('savePrefs', { prefs: '{}' })
assert.equal((await call('listSyncQueue')).ops.filter(op => op.op === 'save_prefs').length, 1)
const themes = [{ name: 'test', pool: null }]
await call('saveThemes', { themes, op: 'themes_update', detail: 'test' })
const state = await call('getState')
assert.equal(state.prefs, '{}')
assert.deepEqual(JSON.parse(state.themes), themes)
assert.equal((await call('requestDiscovery', { kind: 'theme', value: 'test' })).inserted, 1)
assert.equal((await call('repairCoversAndTags')).cards.length, 5)
const { ops } = await call('listSyncQueue', { limit: 200 })
assert.equal(ops.length, (await call('getState')).pendingSync)
assert.ok(ops.length > 0)
assert.equal(Actions.markSynced.request.safeParse({ ids: [] }).success, false)
await call('markSynced', { ids: ops.map(op => op.id) })
assert.equal((await call('getState')).pendingSync, 0)
assert.deepEqual((await call('listSyncQueue')).ops, [])
assert.equal(requests, 1) // Synthetic discovery result, intercepted before any network I/O.
assert.equal(called.size, 15)
const csv = readFileSync(join(dirname(process.argv[3]), 'FIELDS.csv'), 'utf8')
const declared = csv.trim().split('\n').slice(1).map(line => line.split(',').slice(0, 3).join(','))
assert.deepEqual([...observed].sort(), declared.sort())
console.log(JSON.stringify({ actions: called.size, schemas: called.size * 2, rejectedNull: called.size,
  initialItems: initial.items.length, initialPending: initial.pendingSync, acknowledged: ops.length,
  fields: observed.size, interceptedFetches: requests, nativeHost: false }))
