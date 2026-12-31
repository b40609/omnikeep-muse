import assert from 'node:assert/strict'
import test from 'node:test'
import { bindV5, editFrom, onCard } from './v5.mjs'
import { localHost } from './local-host.mjs'

const binding = { owner: 'fixture', instance: 'a', generation: 'g1', destination: 'vm1' }

function fixture(t, call, options = {}) {
  const host = localHost(':memory:', binding)
  t.after(() => host.close())
  const errors = []
  const client = bindV5({ host, binding, call, report: x => errors.push(x), ...options })
  return { host, client, errors }
}

function signal(row) {
  return { ...row, data: { status: 'applied', event_id: 'event-' + row.id, intent_id: 'intent-' + row.id } }
}

test('first row retained, subsequent pages consumed once even as earlier rows disappear', async t => {
  const calls = []
  const { client, host } = fixture(t, async row => {
    calls.push(row.id)
    return row.id === 0 ? { ...row, data: { status: 'exposure_required' } } : signal(row)
  })
  for (let n = 0; n < 205; n++) await client.enqueue('read', 'i', {}, n)
  const one = client.sync()
  assert.equal(one, client.sync())
  assert.deepEqual(await one, { applied: 204, retained: 1 })
  assert.equal(new Set(calls).size, 205)
  assert.deepEqual(host.listsyncqueue({ cursor: null, limit: 100 }).items.map(x => x.id), [0])
  await assert.rejects(client.enqueue('read', 'i', { value: 1 }, 0), /intent_collision/)
})

test('stale reply or wrong item must not acknowledge another operation', async t => {
  const { client, host, errors } = fixture(t, async row => row.id === 1
    ? { ...signal(row), id: 2 } : { ...row, data: { ...signal(row).data, receipt: { item_id: 'other' } } })
  await client.enqueue('read', 'first', {}, 1)
  await client.enqueue('read', 'second', {}, 2)
  assert.deepEqual(await client.sync(), { applied: 0, retained: 2 })
  assert.deepEqual(errors.map(e => e.reason), ['wrong_reply', 'wrong_reply'])
  assert.equal(host.readResult(1), null)
})

test('a revoked owner cannot publish a batch even when the VM already committed', async t => {
  const { host, client } = fixture(t, row => {
    host.identity = () => ({ ...binding, private: false })
    return { ...row, data: { deck: { items: [], batch_id: 'test' } } }
  })
  let imported = false
  host.importDeck = () => { imported = true }
  await client.refill()
  assert.deepEqual(await client.sync(), { applied: 0, retained: 1 })
  assert.equal(imported, false)
})

test('read-only owner can retrieve drafts with approval, never acknowledge', async t => {
  const { host, client } = fixture(t, (row, grant) => {
    assert.ok(grant)
    return { ...row, data: { failures: { items: [], next_row: null } } }
  }, { authorize: () => true })
  const identity = host.identity()
  host.identity = () => ({ ...identity, writable: false })
  assert.deepEqual((await client.request('failures_page')).failures.items, [])
  await assert.rejects(client.request('acknowledge_failure'), /wrong_binding/)
  await assert.rejects(client.discover('rss'), /wrong_binding/)
})

test('host approval is out of band and never supplied by an operation', async t => {
  const { client, host } = fixture(t, () => assert.fail('must not dispatch'))
  await client.enqueue('subscribe', null, { grant: true, authorized: true })
  await assert.rejects(client.request('share', 'i', { grant: true }), /grant_required/)
  assert.deepEqual(await client.sync(), { applied: 0, retained: 1 })
  assert.equal(host.listsyncqueue({ cursor: null, limit: 1 }).items.length, 1)
})

test('wrong generation, clone, collaborator and cursor loops are refused', async t => {
  const { client, host } = fixture(t, () => assert.fail('must not dispatch'))
  const identity = host.identity()
  for (const patch of [{ generation: 'g2' }, { owner: 'b' }, { instance: 'b' }, { original: false },
    { collaborators: 1 }, { private: false }, { readable: false }]) {
    host.identity = () => ({ ...identity, ...patch })
    await assert.rejects(client.request('library'), /wrong_binding/)
  }
  host.identity = () => identity
  host.listsyncqueue = () => ({ items: [], next: 'stuck' })
  await assert.rejects(client.sync(), /invalid_cursor/)
})

test('saved and candidate actions keep different version spaces', () => {
  const card = { batch_id: 'batch', revision: 2, saved: true }
  const proof = { base_rev: 2, base_event: 'original' }
  assert.deepEqual(onCard(card, 'swipe_like', proof), { ...proof, batch_id: 'batch' })
  assert.deepEqual(onCard(card, 'archive', proof), proof)
  assert.deepEqual(onCard({ ...card, saved: false }, 'swipe_reset', null, 'original-vote'),
    { batch_id: 'batch', candidate_revision: 2, target: 'original-vote' })
  assert.throws(() => onCard(card, 'swipe_like', { ...proof, base_rev: 3 }), /wrong_basis/)
  assert.throws(() => editFrom({ rev_seq: 1 }), /missing_basis/)
  assert.deepEqual(editFrom({ rev: 0 }, false), { base_rev: 0, value: false })
})
