/** Verify the installed one-file upload transport, its confirmation rule and retry selection. */
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'

let raw = ''
for await (const chunk of process.stdin) raw += chunk
const { base, token, dataset } = JSON.parse(raw)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const root = process.env.WEB_COMPLETION_CHECKOUT
const load = (name: string) => import(pathToFileURL(root + '/src/' + name + '.ts').href)
const { apiClient } = await load('api/client')
const { uploadDatasetDocument } = await load('api/knowledge-rest')
const { confirmUpload } = await load('pages/knowledge/uploads/confirm-upload')
apiClient.setAuthToken(token)

const path = '/api/v1/datasets/' + dataset + '/documents'
const receipts: number[] = []

/** The product sends uploads with XHR for progress; Node has none, so carry it over real HTTP. */
class NodeXHR {
  status = 0
  responseText = ''
  timeout = 0
  upload = { onprogress: null }
  onload: (() => void) | null = null
  onerror: (() => void) | null = null
  ontimeout: (() => void) | null = null
  onabort: (() => void) | null = null
  #headers: Record<string, string> = {}
  #target = ''

  open(method: string, url: string) {
    const target = new URL(url, base)
    assert.equal(method, 'POST')
    assert.equal(target.pathname, path)
    this.#target = base + target.pathname + target.search
  }

  setRequestHeader(name: string, value: string) {
    this.#headers[name] = value
  }

  send(body: FormData) {
    assert.equal(body.getAll('file').length, 1)
    fetch(this.#target, { method: 'POST', headers: this.#headers, body, redirect: 'error' }).then(
      async (reply) => {
        this.responseText = await reply.text()
        this.status = reply.status
        receipts.push(reply.status)
        this.onload?.()
      },
      () => this.onerror?.(),
    )
  }

  abort() {
    throw new Error('Nothing here cancels an upload')
  }
}

Object.assign(globalThis, { XMLHttpRequest: NodeXHR })
try {
  const valid = new File(['confirmed'], 'valid.txt')
  const invalid = new File(['unsupported'], 'bad.exe')
  const files = [valid, invalid]
  const answers = await Promise.allSettled(files.map((file) => uploadDatasetDocument(dataset, file)))
  const documents = answers.map((answer, index) =>
    answer.status === 'fulfilled' ? confirmUpload(files[index], dataset, answer.value) : undefined,
  )
  assert.ok(documents[0])
  assert.equal(documents[1], undefined)
  assert.equal(answers[1].status, 'rejected')
  assert.match(answers[1].reason.message, /bad\.exe/)
  // The stored document proves its own file only.
  assert.equal(confirmUpload(invalid, dataset, answers[0].value), undefined)
  assert.equal(confirmUpload(valid, 'another-dataset', answers[0].value), undefined)
  const unconfirmed = files.filter((_, index) => !documents[index])
  assert.deepEqual(unconfirmed, [invalid])
  await assert.rejects(() => uploadDatasetDocument(dataset, unconfirmed[0]), /bad\.exe/)
  assert.deepEqual(receipts, [200, 200, 200])
  console.log(JSON.stringify({ id: documents[0].id, receipts }))
} finally {
  Reflect.deleteProperty(globalThis, 'XMLHttpRequest')
}
