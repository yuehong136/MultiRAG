/** Exercise the pinned delete client against the test server with its own JWT. */
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'

let input = ''
for await (const chunk of process.stdin) input += chunk
const { base, token, dataset, target, keep } = JSON.parse(input)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const root = process.env.WEB_COMPLETION_CHECKOUT
assert.ok(root && token && dataset && target && keep && target !== keep)
const { apiClient } = await import(pathToFileURL(root + '/src/api/client.ts').href)
const { knowledgeDocumentAPI } = await import(pathToFileURL(root + '/src/api/knowledge-documents.ts').href)
const transport = globalThis.fetch
const codes: number[] = []
globalThis.fetch = async (url, options) => {
  const path = new URL(String(url)).pathname
  assert.equal(path, '/api/v1/datasets/' + dataset + '/documents')
  assert.equal(options?.method, 'DELETE')
  const response = await transport(base + path, options)
  assert.equal(response.status, 200)
  const { code, data } = await response.clone().json()
  if (code === 0) assert.deepEqual(data, { deleted: 1 })
  codes.push(code)
  return response
}
try {
  apiClient.setAuthToken(token)
  await assert.rejects(knowledgeDocumentAPI.delete([keep, 'missing'], dataset))
  await knowledgeDocumentAPI.delete([target, target], dataset)
  await assert.rejects(knowledgeDocumentAPI.delete([target], dataset))
  assert.deepEqual(codes, [102, 0, 102])
  console.log(JSON.stringify({ codes }))
} finally {
  globalThis.fetch = transport
  apiClient.setAuthToken(null)
}
