// Called from verify_space.py in a new temporary HOME. Connect only to the disposable local fixture.
import assert from 'node:assert/strict'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { bindV5, editFrom, onCard } from './v5.mjs'
import { vmCli } from './cli.mjs'
import { localHost } from './local-host.mjs'

const [root, python, destination] = process.argv.slice(2)
assert.ok(root && root === process.env.HOME && root === process.env.USERPROFILE && destination)
const binding = { owner: 'offline', instance: 'local-test', generation: 'g1', destination }
const file = join(root, 'host.sqlite3')
const call = vmCli(python, ['-B', '-X', 'utf8', join(root, 'omnikeep.pyz')])
const errors = []
let host = localHost(file, binding)
const connect = () => bindV5({ host, binding, call, report: e => errors.push(e) })
let v5 = connect()
const queue = () => host.listsyncqueue({ cursor: null, limit: 100 }).items
const trial = {}

async function automatic() {
  const limit = Date.now() + 35000
  v5.start(200)
  try {
    while (queue().length && Date.now() < limit) await delay(75)
    assert.equal(queue().length, 0, JSON.stringify(errors))
  } finally {
    await v5.stop()
  }
}

try {
  // No agent running while enqueuing. Reopen both host and VM, then let the consumer start itself.
  const id = await v5.discover('rss')
  assert.equal(queue().length, 1)
  host.close()
  host = localHost(file, binding)
  v5 = connect()
  const readDeck = host.readDeck
  host.readDeck = () => ({ items: [] })
  assert.deepEqual(await v5.sync(), { applied: 0, retained: 1 })
  assert.equal(errors.at(-1)?.reason, 'deck_mismatch')
  assert.equal(host.remaining().length, 2)
  assert.equal(queue()[0].id, id)
  const firstBatch = host.remaining()[0].batch_id
  host.readDeck = readDeck
  await automatic()
  const data = host.readResult(id)
  const cards = host.remaining()
  assert.equal(cards.length, 2)
  assert.equal(firstBatch, data.batch_id)
  assert.deepEqual(data.job.result, cards.map(c => c.id))
  assert.equal(data.job.job_id, data.receipt.job_id)
  const lookup = await v5.request('job', null, { job_id: data.job.job_id })
  assert.deepEqual(lookup.job, data.job)
  trial.discovery = { cards: cards.length, jobRev: data.job.rev, lostReadbackRetried: true, duplicateCards: 0 }
  const card = cards[0]
  const created = Date.now()
  await v5.enqueue('exposure', card.id, onCard(card, 'exposure'), 101, created)
  await v5.enqueue('swipe_like', card.id, onCard(card, 'swipe_like'), 103, created)
  await automatic()
  assert.equal(host.remaining().length, 3)
  assert.equal((await v5.request('library')).library.total, 0)
  const target = host.readResult(103).event_id
  await v5.enqueue('swipe_reset', card.id, onCard(card, 'swipe_reset', null, target))
  await automatic()
  assert.equal(host.remaining().length, 3)
  assert.equal(new Set(host.remaining().map(c => c.id)).size, 3)
  trial.refill = { afterSwipe: 1, added: 2, swipable: 3, automatic: true, likeDidNotSave: true }
  const selected = host.remaining()[0]
  await v5.enqueue('exposure', selected.id, onCard(selected, 'exposure'), 110)
  await v5.enqueue('promote', selected.id, onCard(selected, 'promote'), 111)
  const ack = host.marksynced
  host.marksynced = entry => {
    if (entry.id === 111) throw new Error('lost before ack')
    return ack(entry)
  }
  assert.deepEqual(await v5.sync(), { applied: 1, retained: 1 })
  const saved = host.readResult(111)
  assert.equal(saved.current.rev_seq, 2)
  host.close()
  host = localHost(file, binding)
  v5 = connect()
  assert.equal(queue()[0].id, 111)
  await automatic()
  assert.deepEqual(host.readResult(111).receipt, saved.receipt)
  const { detail } = await v5.request('detail', selected.id)
  assert.equal(detail.rev_seq, 2)
  assert.equal((await v5.request('library')).library.total, 1)
  await v5.enqueue('star', selected.id, editFrom(detail), 112)
  await automatic()
  const { detail: current } = await v5.request('detail', selected.id)
  assert.equal(current.rev_seq, 3)
  assert.equal(current.starred, true)
  trial.promotion = { saves: 1, repeatedRevision: 2, afterStar: 3, reopened: true }
  const who = host.identity
  host.identity = () => ({ ...who(), generation: 'other' })
  await assert.rejects(v5.request('state'), /wrong_binding/)
  host.identity = who
  await assert.rejects(v5.request('failures_page'), /grant_required/)
  await v5.enqueue('save_note', 'note-a', { note: '測試草稿' }, 201)
  const read = host.readResult
  host.readResult = () => null
  assert.deepEqual(await v5.sync(), { applied: 0, retained: 1 })
  assert.equal(errors.at(-1)?.reason, 'result_mismatch')
  host.readResult = read
  await automatic()
  assert.equal((await v5.request('library', null, { q: '測試草稿' })).library.total, 1)
  assert.equal((await v5.request('state')).state.pending.total, 0)
  assert.equal(queue().length, 0)
  trial.queue = { pending: 0, stoppedAndReopened: true, missingIdsTolerated: true, wrongGenerationRefused: true,
    failedResultRetried: true, failedAckRetried: true, unapprovedPrivateReadRefused: true }
  process.stdout.write(JSON.stringify(trial))
} finally {
  await v5.stop()
  host.close()
}
