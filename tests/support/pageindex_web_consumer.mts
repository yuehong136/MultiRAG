import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'

const { root, base, token, kb, doc } = JSON.parse(process.env.PAGEINDEX_TEST!)
const { apiClient } = await import(pathToFileURL(root + '/src/api/client.ts').href)
const { knowledgeRetrievalAPI } = await import(pathToFileURL(root + '/src/api/knowledge-retrieval.ts').href)
apiClient.setAuthToken(token)
const originalFetch = globalThis.fetch
globalThis.fetch = (url, init) => {
  const { pathname, search } = new URL(String(url), base)
  assert.equal(pathname, '/api/v1/datasets/search')
  return originalFetch(base + pathname + search, init)
}
try {
  for (const [enabled, value, expected] of [
    [false, 'match', ['Intro passage']],
    [true, 'match', ['Evidence', 'Intro passage']],
    [true, 'missing', []],
    [true, 'match', ['Evidence', 'Intro passage']],
  ] as const) {
    const result = await knowledgeRetrievalAPI.test({
      kb_ids: [kb], doc_ids: [doc], question: 'Evidence', search_mode: { type: 'dense' },
      similarity_threshold: 0, toc_enhance: enabled,
      meta_data_filter: { method: 'manual', manual: [{ key: 'section', op: '=', value }] },
    })
    assert.deepEqual(result.chunks.map((hit: { text: string }) => hit.text.trim()).sort(), expected)
    for (const hit of result.chunks) {
      assert.equal(hit.doc_id, doc)
      assert.equal(hit.kb_id, kb)
    }
  }
} finally {
  globalThis.fetch = originalFetch
}
