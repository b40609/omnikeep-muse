// Disposable, headless contract host for local acceptance. This does not establish a Meta identity.
import { DatabaseSync } from 'node:sqlite'
import { isDeepStrictEqual } from 'node:util'

export function localHost(file, binding) {
  const db = new DatabaseSync(file)
  db.exec(`
    PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS binding(singleton INTEGER PRIMARY KEY CHECK(singleton=1), pin TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS operations(
      seq INTEGER PRIMARY KEY, id TEXT UNIQUE, original TEXT NOT NULL, result TEXT, synced INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS batches(batch TEXT PRIMARY KEY, data TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS cards(
      seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, batch TEXT NOT NULL, slot TEXT NOT NULL, swiped INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS library(id TEXT PRIMARY KEY, rev INTEGER NOT NULL, card TEXT NOT NULL);
  `)
  const encode = JSON.stringify
  const get = (sql, ...args) => db.prepare(sql).get(...args)
  const run = (sql, ...args) => db.prepare(sql).run(...args)
  run('INSERT OR IGNORE INTO binding VALUES (1,?)', encode(binding))
  const pin = JSON.parse(get('SELECT pin FROM binding').pin)
  if (!isDeepStrictEqual(pin, binding)) {
    db.close()
    throw new Error('wrong_binding')
  }
  function atomic(write) {
    db.exec('BEGIN IMMEDIATE')
    try {
      const result = write()
      db.exec('COMMIT')
      return result
    } catch (error) {
      db.exec('ROLLBACK')
      throw error
    }
  }
  function original(row) {
    const stored = get('SELECT * FROM operations WHERE id=?', encode(row.id))
    if (!stored || !isDeepStrictEqual(JSON.parse(stored.original), row)) throw new Error('intent_collision')
    return stored
  }
  return {
    identity: () => ({ ...pin, private: true, original: true, collaborators: 0, writable: true }),
    close: () => db.close(),
    enqueue(row) {
      return atomic(() => {
        run('INSERT OR IGNORE INTO operations(id,original) VALUES(?,?)', encode(row.id), encode(row))
        original(row)
        return row.id
      })
    },
    listsyncqueue({ cursor, limit }) {
      const rows = db.prepare('SELECT seq,original FROM operations WHERE synced=0 AND seq>? ORDER BY seq LIMIT ?')
        .all(cursor ?? 0, limit + 1)
      return { items: rows.slice(0, limit).map(r => JSON.parse(r.original)), next: rows.length > limit ? rows[limit - 1].seq : null }
    },
    importDeck(deck) {
      atomic(() => {
        const batch = deck.batch_id
        run('INSERT OR REPLACE INTO batches VALUES(?,?)', batch, encode(deck))
        const ids = new Set(deck.items.map(card => card.id))
        for (const previous of db.prepare('SELECT id FROM cards WHERE batch=?').all(batch)) {
          if (!ids.has(previous.id)) run('DELETE FROM cards WHERE id=? AND batch=?', previous.id, batch)
        }
        for (const card of deck.items) {
          run(`INSERT INTO cards(id,batch,slot) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE
                SET slot=excluded.slot WHERE cards.batch=excluded.batch`, card.id, batch, encode(card))
        }
      })
    },
    readDeck: batch => JSON.parse(get('SELECT data FROM batches WHERE batch=?', batch).data),
    remaining: () => db.prepare('SELECT slot FROM cards WHERE swiped=0 ORDER BY seq').all().map(r => JSON.parse(r.slot)),
    applyResult(row, data) {
      atomic(() => {
        original(row)
        const card = data.current
        if (card) {
          run(`INSERT INTO library VALUES(?,?,?) ON CONFLICT(id) DO UPDATE
                SET rev=excluded.rev, card=excluded.card WHERE excluded.rev>=library.rev`,
          card.id, card.rev_seq, encode(card))
          run('DELETE FROM cards WHERE id=?', card.id)
        }
        if (!card && data.event_id && ['swipe_like', 'swipe_skip', 'swipe_dislike'].includes(row.op)) {
          run('UPDATE cards SET swiped=1 WHERE id=? AND batch=?', row.itemId, JSON.parse(row.payload).batch_id)
        }
        run('UPDATE operations SET result=? WHERE id=?', encode(data), encode(row.id))
      })
    },
    readResult: id => JSON.parse(get('SELECT result FROM operations WHERE id=?', encode(id))?.result ?? 'null'),
    marksynced(row) {
      return atomic(() => {
        if (!original(row).result) throw new Error('missing_result')
        run('UPDATE operations SET synced=1 WHERE id=?', encode(row.id))
        return { id: row.id, synced: true }
      })
    },
  }
}
