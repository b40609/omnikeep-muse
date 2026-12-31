// Only run on the reviewed private export. Import definitions without invoking handlers.
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const root = process.cwd()
const { isAction, z } = await import(pathToFileURL(Bun.resolveSync('@hatch/space-sdk', root)).href)
const { Actions } = await import(pathToFileURL(join(root, 'server/src/actions.ts')).href)
const schemas = Object.entries(Actions).map(([name, spec]) => {
  if (!isAction(spec) || typeof spec.handler !== 'function') throw Error('invalid action')
  return [name, {
    ...(spec.privileged !== undefined && { privileged: spec.privileged }),
    request: z.toJSONSchema(spec.request, { io: 'input' }),
    response: z.toJSONSchema(spec.response, { io: 'output' }),
  }]
})
process.stdout.write(JSON.stringify(Object.fromEntries(schemas)))
