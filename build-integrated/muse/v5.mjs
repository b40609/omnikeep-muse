// Nonvisual bridge for a trusted private host. No DOM, network endpoint, or implicit account selection.
const queued = new Set([
  'deck', 'exposure', 'read', 'progress', 'finish', 'save_link', 'save_note', 'promote',
  'title', 'note', 'resolve_note', 'tag_add', 'tag_remove', 'star', 'unstar', 'archive', 'unarchive',
  'delete', 'restore', 'swipe_like', 'swipe_skip', 'swipe_dislike', 'swipe_reset',
  'like', 'skip', 'dislike', 'retract', 'subscribe', 'pause', 'resume', 'tick',
  'profile_patch', 'themes_update', 'profile_replace', 'discovery_request', 'receive',
])
const direct = new Set([
  'detail', 'excerpt', 'failures_page', 'acknowledge_failure', 'library', 'tags', 'job',
  'share', 'download', 'attachment', 'profile', 'state', 'sources', 'changes', 'basis',
])
const privileged = new Set([
  'subscribe', 'resume', 'tick', 'profile_replace', 'share', 'download', 'attachment',
  'receive', 'failures_page', 'acknowledge_failure',
])
const validId = x => (Number.isSafeInteger(x) && x >= 0) ||
  (typeof x === 'string' && x.trim().length > 0 && x.trim() === x && x.length <= 160)
const check = (ok, code) => { if (!ok) throw new Error(code) }

function same(x, y) {
  if (x === y) return true
  if (!x || !y || typeof x !== 'object' || typeof y !== 'object' || Array.isArray(x) !== Array.isArray(y)) return false
  const keys = Object.keys(x)
  return keys.length === Object.keys(y).length && keys.every(k => Object.hasOwn(y, k) && same(x[k], y[k]))
}

// Use only the basis saved when the editor or card opened.
export function editFrom(view, value) {
  const base_rev = view.rev_seq ?? view.base_rev ?? view.rev
  check(Number.isSafeInteger(base_rev) && base_rev >= 0 && (!base_rev || view.base_event), 'missing_basis')
  return { base_rev, ...(base_rev ? { base_event: view.base_event } : {}), ...(value === undefined ? {} : { value }) }
}

export function onCard(card, op, basis, target) {
  const batch_id = card.batch_id
  if (op === 'exposure' || !card.saved) {
    return { batch_id, candidate_revision: card.revision, ...(target === undefined ? {} : { target }) }
  }
  check(basis?.base_rev === card.revision, 'wrong_basis')
  if (['archive', 'unarchive', 'delete', 'restore'].includes(op)) return editFrom(basis)
  const undo = op === 'swipe_reset' || op === 'retract'
  return { batch_id, ...editFrom(basis, undo ? target : undefined), ...(op === 'unstar' ? { target } : {}) }
}

export function bindV5({ host, binding, call, authorize = () => false, report = () => {}, lowWater = 1 }) {
  check(Number.isInteger(lowWater) && lowWater >= 0 && lowWater <= 99, 'invalid_watermark')
  const pinned = Object.freeze({ ...binding })
  for (const k of ['owner', 'instance', 'generation', 'destination']) {
    check(typeof pinned[k] === 'string' && validId(pinned[k]), 'missing_binding')
  }
  const { destination } = pinned
  let active = false, timer, pending, again = false

  async function verify(write = true) {
    const identity = await host.identity()
    check(identity?.private === true && identity.original === true && identity.collaborators === 0 &&
      identity.readable !== false && (!write || identity.writable === true) &&
      ['owner', 'instance', 'generation'].every(k => identity[k] === pinned[k]),
    'wrong_binding')
  }

  function row(op, itemId, payload, id, createdAtMs) {
    check(validId(id) && Number.isSafeInteger(createdAtMs) && createdAtMs >= 0, 'bad_operation')
    return { id, op, itemId, payload: JSON.stringify(payload), createdAtMs, destination }
  }

  async function send(entry) {
    check(entry.destination === destination && validId(entry.id), 'wrong_destination')
    const write = queued.has(entry.op) || entry.op === 'acknowledge_failure'
    await verify(write)
    const granted = privileged.has(entry.op)
    if (granted) check(await authorize(structuredClone(entry), pinned) === true, 'grant_required')
    await verify(write)
    const result = await call(structuredClone(entry), granted)
    await verify(write)
    check(['id', 'op', 'itemId', 'destination', 'createdAtMs'].every(k => result?.[k] === entry[k]) &&
      result.data && typeof result.data === 'object', 'wrong_reply')
    return result.data
  }

  async function request(op, itemId = null, payload = {}) {
    check(direct.has(op), 'queue_required')
    return send(row(op, itemId, payload, crypto.randomUUID(), Date.now()))
  }

  async function enqueue(op, itemId = null, payload = {}, id = crypto.randomUUID(), at = Date.now()) {
    check(queued.has(op), 'unknown_op')
    await verify()
    const entry = row(op, itemId, payload, id, at)
    check(await host.enqueue(structuredClone(entry), pinned) === id, 'not_persisted')
    if (active) wake()
    return id
  }

  async function deliver(entry) {
    check(queued.has(entry.op), 'unknown_op')
    const data = await send(entry)
    const { deck, ...result } = data
    const reviewed = result.acknowledged === true && result.intent_id &&
      ['conflict', 'tombstone', 'blocked_dependency', 'refused', 'rejected'].includes(result.status)
    if (reviewed) {
      check(!deck, 'wrong_reply')
    } else if (['deck', 'tick', 'discovery_request'].includes(entry.op)) {
      check(deck?.batch_id && Array.isArray(deck.items) &&
        deck.items.every(c => c.batch_id === deck.batch_id && c.id && c.revision > 0) &&
        new Set(deck.items.map(c => c.id)).size === deck.items.length, 'invalid_deck')
      if (entry.op === 'discovery_request') {
        check(data.status === 'applied' && data.job?.job_status === 'complete' &&
          data.job.job_id === data.receipt?.job_id && deck.items.every(c => data.job.result.includes(c.id)),
        'unfinished_job')
      }
      // Host replaces a batch by batch_id, including an empty or shortened replay. Never enqueue impressions here.
      await host.importDeck(structuredClone(deck), pinned)
      await verify()
      check(same(await host.readDeck(deck.batch_id, pinned), deck), 'deck_mismatch')
      result.batch_id = deck.batch_id
    } else if (entry.op === 'receive') {
      check(['saved', 'deleted'].includes(data.received?.status), 'receive_failed')
    } else {
      check(!deck && ['applied', 'duplicate'].includes(result.status) && result.intent_id, 'unconfirmed')
      if (entry.itemId !== null) {
        if (result.receipt) {
          check(result.receipt.item_id === entry.itemId && result.current?.id === entry.itemId &&
            result.current.rev_seq >= result.receipt.rev && result.basis?.base_rev === result.current.rev_seq &&
            result.basis?.sync_generation === destination, 'wrong_reply')
        } else {
          check(typeof result.event_id === 'string' && result.event_id.length > 0, 'wrong_reply')
        }
      }
    }
    await verify()
    // Write projections without creating new user operations. Even an interrupted acknowledgment is replayable.
    await host.applyResult(structuredClone(entry), structuredClone(result), pinned)
    await verify()
    check(same(await host.readResult(entry.id, pinned), result), 'result_mismatch')
    await verify()
    const ack = await host.marksynced(structuredClone(entry), pinned)
    check(ack?.id === entry.id && ack.synced === true, 'ack_mismatch')
    return reviewed ? 'reviewed' : 'applied'
  }

  async function drain() {
    let cursor = null, applied = 0, retained = 0, reviewed = 0, consumed = false
    const cursors = new Set()
    do {
      await verify()
      const page = await host.listsyncqueue({ cursor, limit: 100 }, pinned)
      check(Array.isArray(page?.items) && page.items.length <= 100, 'invalid_page')
      for (const entry of page.items) {
        try {
          if (await deliver(structuredClone(entry)) === 'reviewed') {
            reviewed++
          } else {
            applied++
            if (['swipe_like', 'swipe_skip', 'swipe_dislike', 'promote'].includes(entry.op) &&
                (typeof entry.payload === 'string' ? JSON.parse(entry.payload) : entry.payload).batch_id) consumed = true
          }
        } catch (err) {
          // A bad row must not block later exposures or independent work. No private payloads in diagnostics.
          retained++
          report({ stage: 'retained', id: entry?.id, reason: safeError(err) })
        }
      }
      cursor = page.next
      check(cursor === null || (validId(cursor) && !cursors.has(cursor)), 'invalid_cursor')
      cursors.add(cursor)
    } while (cursor !== null)
    if (consumed) {
      await verify()
      const remaining = await host.remaining(pinned)
      if (remaining.length <= lowWater) {
        await enqueue('deck', null, { omit: remaining.map(c => c.id) })
      }
    }
    return { applied, retained, ...(reviewed ? { reviewed } : {}) }
  }

  function sync() {
    if (!pending) pending = drain().finally(() => { pending = undefined })
    return pending
  }

  function wake() {
    if (pending) {
      again = true
      return
    }
    void sync().catch(err => report({ stage: 'poll', reason: safeError(err) })).finally(() => {
      if (active && again) {
        again = false
        wake()
      }
    })
  }

  function start(intervalMs = 15000) {
    check(Number.isSafeInteger(intervalMs) && intervalMs >= 100, 'invalid_interval')
    if (active) return
    active = true
    wake()
    timer = setInterval(wake, intervalMs)
  }

  function stop() {
    active = false
    again = false
    clearInterval(timer)
    return pending
  }

  return Object.freeze({ request, enqueue, sync, start, stop,
    refill: (options = {}) => enqueue('deck', null, options),
    discover: platform => enqueue('discovery_request', null, { kind: 'platform', value: platform }),
  })
}

function safeError(error) {
  const allowed = ['wrong_binding', 'wrong_destination', 'unknown_op', 'grant_required', 'wrong_reply',
    'unconfirmed', 'unfinished_job', 'invalid_deck', 'deck_mismatch', 'result_mismatch', 'ack_mismatch',
    'invalid_page', 'invalid_cursor', 'resync_required', 'intent_collision', 'stale_candidate']
  return allowed.includes(error?.message) ? error.message : 'delivery_failed'
}
