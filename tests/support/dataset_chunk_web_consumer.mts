/** Fixed production Web methods against registered HTTP and owned SQL/doc stores. */
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'

const root = process.env.WEB_DATASET_CHECKOUT
const base = process.env.DATASET_CHUNK_WEB_BASE
const token = process.env.DATASET_CHUNK_WEB_TOKEN
const ids = JSON.parse(process.env.DATASET_CHUNK_WEB_IDS || '{}') as Record<string, string>
assert.ok(root && base && token && ids.a && ids.b && ids.foreign)
const { apiClient } = await import(pathToFileURL(`${root}/src/api/client.ts`).href)
const { knowledgeDocumentAPI } = await import(pathToFileURL(`${root}/src/api/knowledge-documents.ts`).href)
const { knowledgeMetadataAPI } = await import(pathToFileURL(`${root}/src/api/knowledge-metadata.ts`).href)
const { knowledgeTagAPI } = await import(pathToFileURL(`${root}/src/api/knowledge-tags.ts`).href)
const { knowledgeRestConfig } = await import(pathToFileURL(`${root}/src/api/knowledge-config.ts`).href)
// The UI reads a source via listChunks. Exercise the separate single-read
// route with the same authenticated Web transport.
const readOne = (dataset: string, document: string, chunk: string) =>
  apiClient.get(
    `/v1/datasets/${encodeURIComponent(dataset)}/documents/${encodeURIComponent(document)}/chunks/${encodeURIComponent(chunk)}`,
    knowledgeRestConfig,
  )
const originalFetch = globalThis.fetch
const responses: Array<{ method: string; path: string; http: number; code: number }> = []
globalThis.fetch = async (input, options) => {
  const url = new URL(String(input))
  assert.match(url.pathname, /^\/api\/v1\/datasets(?:\/|$)/)
  const response = await originalFetch(`${base}${url.pathname}${url.search}`, options)
  const body = await response.clone().json()
  responses.push({ method: options?.method || 'GET', path: url.pathname + url.search, http: response.status, code: body.code })
  return response
}
try {
  apiClient.setAuthToken(token)
  const scope = { kb_id: ids.a, doc_id: 'doc-a' }
  const listed = await knowledgeDocumentAPI.listChunks({ ...scope, page: 1, size: 1, id: 'chunk-a' })
  assert.equal(listed.total, 1)
  assert.equal(listed.doc.id, scope.doc_id)
  assert.equal(listed.doc.kb_id, scope.kb_id)
  assert.equal(listed.doc.parser_id, 'naive')
  assert.equal(listed.doc.token_num, 0)
  assert.equal(listed.doc.chunk_num, 0)
  assert.equal(listed.chunks.length, 1)
  const chunk = listed.chunks[0]
  assert.equal(chunk.chunk_id, 'chunk-a')
  assert.equal(chunk.doc_id, 'doc-a')
  assert.equal(chunk.content_with_weight, 'body a')
  assert.equal(chunk.available_int, 0)
  const exact = await readOne(ids.a, 'doc-a', 'chunk-a')
  assert.equal(exact.id, chunk.chunk_id)
  assert.equal(exact.doc_id, chunk.doc_id)
  assert.equal(exact.kb_id, ids.a)
  assert.equal(exact.content_with_weight, chunk.content_with_weight)
  assert.equal(exact.available_int, 0)
  assert.ok(!('q_2_vec' in exact))
  const disabled = await knowledgeDocumentAPI.listChunks({ ...scope, id: 'chunk-a', available_int: 0 })
  assert.equal(disabled.total, 1)
  assert.deepEqual(disabled.chunks, [chunk])
  const metadata = await knowledgeMetadataAPI.getFlattened([ids.a, ids.b])
  assert.deepEqual(metadata.rank, { '0': ['doc-a', 'doc-b'] })
  assert.deepEqual(metadata.enabled, { false: ['doc-a', 'doc-b'] })
  await assert.rejects(() => knowledgeMetadataAPI.getFlattened([ids.a, ids.foreign]))
  await assert.rejects(() => readOne(ids.a, 'doc-b', 'chunk-a'))
  await assert.rejects(() => readOne(ids.foreign, 'doc-foreign', 'chunk-foreign'))
  await knowledgeTagAPI.delete(ids.a, ['web-remove'])
  assert.deepEqual(responses.map(({ code }) => code), [0, 0, 0, 0, 403, 404, 403, 0])
  assert.equal(new URL(responses[0].path, base).searchParams.get('id'), 'chunk-a')
  assert.equal(new URL(responses[2].path, base).searchParams.get('available'), 'false')

  const expected = ['batch-four', 'batch-one', 'batch-three', 'batch-two', 'chunk-a']
  const paged: string[] = []
  for (const page of [1, 2, 3]) {
    const result = await knowledgeDocumentAPI.listChunks({ ...scope, page, size: 2 })
    assert.equal(result.total, 5)
    assert.equal(result.chunks.length, page === 3 ? 1 : 2)
    for (const item of result.chunks) paged.push(item.chunk_id)
  }
  assert.deepEqual(paged.sort(), expected)
  await Promise.all(Array.from({ length: 5 }, async () => {
    for (let i = 0; i < 4; i++) {
      const result = await knowledgeDocumentAPI.listChunks(scope)
      assert.equal(result.total, 5)
      assert.deepEqual(result.chunks.map((item: { chunk_id: string }) => item.chunk_id).sort(), expected)
    }
  }))
  assert.equal(responses.length, 31)
  const matching = await knowledgeDocumentAPI.listChunks({ ...scope, keywords: '  fixture  ', page: 2, size: 2 })
  assert.equal(matching.total, 4)
  assert.equal(matching.chunks.length, 2)
  for (const item of matching.chunks) {
    assert.ok(expected.includes(item.chunk_id))
    assert.equal(item.content_with_weight, 'fixture ' + item.chunk_id.slice('batch-'.length))
  }
  const first = await knowledgeDocumentAPI.listChunks({ ...scope, keywords: 'fixture', page: 1, size: 2 })
  assert.equal(first.total, 4)
  assert.equal(first.chunks.length, 2)
  assert.deepEqual(
    [...first.chunks, ...matching.chunks].map(item => item.chunk_id).sort(),
    expected.filter(id => id !== 'chunk-a'),
  )
  const multi = await knowledgeDocumentAPI.listChunks({ ...scope, keywords: 'fixture three', page: 1, size: 8 })
  assert.ok(multi.total > 0 && multi.total <= 4)
  assert.ok(multi.chunks.some(item => item.chunk_id === 'batch-three'))
  assert.ok(!multi.chunks.some(item => item.chunk_id === 'chunk-a'))
  const { knowledgeAPI } = await import(pathToFileURL(`${root}/src/api/knowledge.ts`).href)
  const beforeList = responses.length
  const directory = await knowledgeAPI.knowledgeBase.list({ keywords: 'window-fixture', page: 1, page_size: 205 })
  assert.equal(directory.total, 205)
  assert.equal(directory.kbs.length, 205)
  assert.equal(new Set(directory.kbs.map((item: { id: string }) => item.id)).size, 205)
  for (const entry of directory.kbs) assert.match(entry.name, /^window-fixture /)
  const pages = responses.slice(beforeList).map(row => new URL(row.path, base).searchParams)
  assert.deepEqual(pages.map(params => params.get('page')), ['1', '2', '3'])
  for (const params of pages) {
    assert.equal(params.get('page_size'), '100')
    assert.equal(params.get('keywords'), 'window-fixture')
  }
  console.log(JSON.stringify({ passed: true, responses }))
} finally {
  globalThis.fetch = originalFetch
}
