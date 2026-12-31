// Bidirectional test pipe. Each request traverses bindV5, the real VM, and the local host.
import assert from 'node:assert/strict'
import { createInterface } from 'node:readline'
import { bindV5 } from './v5.mjs'
import { localHost } from './local-host.mjs'

const lines = createInterface({ input: process.stdin, crlfDelay: Infinity })[Symbol.asyncIterator]()
const emit = data => process.stdout.write(JSON.stringify(data) + '\n')
const next = async () => {
  const { done, value } = await lines.next()
  return done ? null : JSON.parse(value)
}
const binding = { owner: 'fixture', instance: 'test', generation: 'g1', destination: (await next()).destination }
const host = localHost(':memory:', binding)
let grant = false
const v5 = bindV5({
  binding, host,
  authorize: () => grant,
  async call(entry, granted) {
    emit({ entry, granted })
    return next()
  },
})
try {
  for (let cmd = await next(); cmd; cmd = await next()) {
    const { id, op, itemId, payload, createdAtMs } = cmd.request
    grant = cmd.grant
    const params = JSON.parse(payload)
    if (cmd.mode === 'request') {
      emit({ data: await v5.request(op, itemId, params) })
      continue
    }
    await v5.enqueue(op, itemId, params, id, createdAtMs)
    const stats = await v5.sync()
    const queued = host.listsyncqueue({ cursor: null, limit: 100 }).items.some(x => x.id === id)
    if (cmd.status === 'conflict') {
      assert.ok(queued && stats.retained === 1 && !host.readResult(id))
      emit({ retained: id })
      continue
    }
    assert.ok(!queued && stats.applied >= 1, op)
    const data = host.readResult(id)
    if (data.batch_id) {
      data.deck = host.readDeck(data.batch_id)
      delete data.batch_id
    }
    emit({ data })
  }
  assert.deepEqual(host.listsyncqueue({ cursor: null, limit: 100 }).items, [])
} finally {
  host.close()
}
