/** Verify the installed upload transport, partial response decoder and retry selection. */
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'

let raw = ''
for await (const chunk of process.stdin) raw += chunk
const { base, token, dataset } = JSON.parse(raw)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const root = process.env.WEB_COMPLETION_CHECKOUT
const load = (name: string) => import(pathToFileURL(root + '/src/' + name + '.ts').href)
const { apiClient } = await load('api/client')
const { uploadDatasetDocuments, getPartialDatasetUpload } = await load('api/knowledge-rest')
const { reconcileDocumentUploads } = await load('pages/knowledge/documents/upload-feedback')
apiClient.setAuthToken(token)
const transport = globalThis.fetch
const receipts: number[] = []
globalThis.fetch = async (url, options) => {
  const target = new URL(String(url))
  assert.equal(target.pathname, '/api/v1/datasets/' + dataset + '/documents')
  const result = await transport(base + target.pathname + target.search, { ...options, redirect: 'error' })
  receipts.push(result.status)
  return result
}
try {
  const valid = new File(['confirmed'], 'valid.txt')
  const invalid = new File(['unsupported'], 'bad.exe')
  const files = [valid, invalid]
  const error = await uploadDatasetDocuments(dataset, files).then(() => null, (e: unknown) => e)
  assert.match(error.message, /bad\.exe/)
  const partial = getPartialDatasetUpload(error, files.length, dataset)
  const { confirmed, unconfirmed, valid: matched } = reconcileDocumentUploads(files, partial)
  assert.ok(matched)
  assert.equal(confirmed.length, 1)
  assert.equal(confirmed[0].file, valid)
  assert.deepEqual(unconfirmed, [invalid])
  await assert.rejects(() => uploadDatasetDocuments(dataset, unconfirmed), /bad\.exe/)
  assert.deepEqual(receipts, [200, 200])
  console.log(JSON.stringify({ id: confirmed[0].document.id, receipts }))
} finally {
  globalThis.fetch = transport
}
