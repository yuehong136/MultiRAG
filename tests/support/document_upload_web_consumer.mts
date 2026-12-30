/** Run the pinned Web upload queue, XHR transport and retry action against scratch HTTP. */
import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { pathToFileURL } from 'node:url'

let raw = ''
for await (const chunk of process.stdin) raw += chunk
const { base, token, dataset } = JSON.parse(raw)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const root = process.env.WEB_COMPLETION_CHECKOUT
assert.ok(root)
const require = createRequire(pathToFileURL(root + '/package.json'))
const { createServer } = await import(pathToFileURL(require.resolve('vite')).href)
const { JSDOM } = require('jsdom')
const dom = new JSDOM('', { url: base })
const cacheDir = await mkdtemp(join(tmpdir(), 'upload-vite-'))
let acceptedResponse: unknown
const receipts: { name: string, status: number, code: number, message: string }[] = []
class ScratchXHR extends dom.window.XMLHttpRequest {
  open(method: string, url: string) {
    const target = new URL(url, base)
    assert.equal(method, 'POST')
    assert.equal(target.pathname, '/api/v1/datasets/' + dataset + '/documents')
    super.open(method, base + target.pathname + target.search)
  }
  send(body: FormData) {
    const files = body.getAll('file')
    assert.equal(files.length, 1)
    const name = (files[0] as File).name
    this.addEventListener('load', () => {
      const { code, message, data } = JSON.parse(this.responseText)
      if (code === 0) acceptedResponse = data
      receipts.push({ name, status: this.status, code, message })
    })
    super.send(body)
  }
}
let vite
try {
  vite = await createServer({
    root,
    cacheDir,
    configFile: false,
    // Only SSR modules run here. A background browser scan can still be
    // writing deps_temp when the fixture removes its private cache.
    optimizeDeps: { noDiscovery: true, include: [] },
    resolve: { alias: { '@': root + '/src' } },
    server: { middlewareMode: true, hmr: false, watch: null },
    appType: 'custom',
    logLevel: 'error',
  })
  const { apiClient } = await vite.ssrLoadModule(root + '/src/api/client.ts')
  const { confirmUpload } = await vite.ssrLoadModule(root + '/src/pages/knowledge/uploads/confirm-upload.ts')
  const queue = await vite.ssrLoadModule(root + '/src/pages/knowledge/uploads/upload-store.ts')
  const { File, FormData } = dom.window
  Object.assign(globalThis, { window: dom.window, document: dom.window.document, File, FormData, XMLHttpRequest: ScratchXHR })
  apiClient.setAuthToken(token)
  const unwatch = queue.watchUploads(dataset)
  const waitForUploads = async () => {
    const until = Date.now() + 15_000
    while (queue.pendingFiles(dataset).length) {
      assert.ok(Date.now() < until, 'upload queue did not settle')
      await delay(10)
    }
    return queue.uploadStore.getState().items
  }
  try {
    const valid = new File(['confirmed'], 'valid.txt')
    const invalid = new File(['unsupported'], 'bad.exe')
    queue.startUploads(dataset, [{ file: valid }, { file: invalid }], { parse: false })
    const [confirmed, rejected] = await waitForUploads()
    assert.equal(confirmed.file, valid)
    assert.equal(confirmed.status, 'done')
    assert.ok(confirmed.documentId)
    assert.equal(rejected.file, invalid)
    assert.equal(rejected.status, 'failed')
    assert.equal(rejected.documentId, undefined)
    assert.equal(receipts.length, 2)
    // A successful response confirms only its own file and dataset.
    assert.equal(confirmUpload(valid, dataset, acceptedResponse)?.id, confirmed.documentId)
    assert.equal(confirmUpload(invalid, dataset, acceptedResponse), undefined)
    assert.equal(confirmUpload(valid, 'another-dataset', acceptedResponse), undefined)
    // The retry action is a no-op for a confirmed file, even when called directly.
    queue.retryUpload(confirmed.id)
    queue.retryUpload(rejected.id)
    const [stored, retry] = await waitForUploads()
    assert.equal(stored.documentId, confirmed.documentId)
    assert.equal(stored.status, 'done')
    assert.equal(retry.status, 'failed')
    assert.equal(retry.documentId, undefined)
    assert.deepEqual(receipts.map(r => r.status), [200, 200, 200])
    assert.equal(receipts[2].name, invalid.name)
    assert.deepEqual(receipts.filter(r => r.code === 0).map(r => r.name), [valid.name])
    for (const response of receipts.filter(r => r.code !== 0)) {
      assert.equal(response.name, invalid.name)
      assert.equal(response.code, 500)
      assert.match(response.message, /bad\.exe/)
    }
    console.log(JSON.stringify({ id: stored.documentId, receipts: receipts.map(r => r.status) }))
  } finally {
    unwatch()
    queue.clearUploads()
  }
} finally {
  await vite?.close()
  dom.window.close()
  await rm(cacheDir, { recursive: true, force: true })
}
