/** Independent Web client driving the registered Python HTTP server. */
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'

const root = process.env.WEB_DATASET_CHECKOUT
const base = process.env.DATASET_WINDOW_BASE
const owner = process.env.DATASET_WINDOW_OWNER
const token = process.env.DATASET_WINDOW_TOKEN
const kb_id = process.env.DATASET_WINDOW_ID
const doc_id = process.env.DATASET_WINDOW_DOC
assert.ok(root && base && owner && token && kb_id && doc_id)
const ids: string[] = JSON.parse(process.env.DATASET_WINDOW_SELECTION!)
assert.equal(ids.length, 207)
const { apiClient, APIError } = await import(pathToFileURL(`${root}/src/api/client.ts`).href)
const { knowledgeAPI } = await import(pathToFileURL(`${root}/src/api/knowledge.ts`).href)
const { knowledgeDocumentAPI } = await import(pathToFileURL(`${root}/src/api/knowledge-documents.ts`).href)
const originalFetch = globalThis.fetch
const datasetRequests: URLSearchParams[] = []
const rawContents = new Map<string, string>()
globalThis.fetch = async (input, options) => {
  const url = new URL(String(input))
  const datasets = url.pathname === '/api/v1/datasets'
  assert.ok(datasets || url.pathname === `/api/v1/datasets/${kb_id}/documents/${doc_id}/chunks`)
  assert.equal(options?.method ?? 'GET', 'GET')
  const response = await originalFetch(`${base}${url.pathname}${url.search}`, options)
  assert.equal(response.status, 200)
  const body = await response.clone().json()
  const denied = datasets && url.searchParams.getAll('ids').some((id) => ids.slice(205).includes(id))
  if (body.code !== (denied ? 102 : 0))
    throw new Error('Unexpected dataset response code ' + body.code)
  if (denied) assert.ok(!body.data)
  if (datasets) {
    datasetRequests.push(url.searchParams)
  } else {
    for (const row of body.data.chunks) {
      assert.equal(
        Object.keys(row).some((key) => key === 'vector' || /^q_\d+_vec$/.test(key)),
        false,
      )
      rawContents.set(row.id, row.content)
    }
  }
  return response
}
try {
  apiClient.setAuthToken(token)
  const totals: number[] = []
  for (const [total, keywords, parser, page, size, expected] of [
    [0, 'missing-window', undefined, 1, 205, [1]],
    [100, 'window-fixture 0', undefined, 1, 205, [1]],
    [101, 'window-fixture', 'manual', 1, 205, [1, 2]],
    [205, 'window-fixture', undefined, 1, 205, [1, 2, 3]],
    [205, 'window-fixture', undefined, 2, 125, [2, 3]],
  ] as const) {
    const before = datasetRequests.length
    const result = await knowledgeAPI.knowledgeBase.list({
      page,
      page_size: size,
      keywords,
      parser_id: parser,
      owner_ids: [owner, owner],
      orderby: 'update_time',
      desc: false,
    })
    totals.push(result.total)
    assert.equal(result.total, total)
    const offset = (page - 1) * size
    const names = Array.from(
      { length: Math.min(size, total - offset) },
      (_, i) => 'window-fixture ' + String(i + offset).padStart(3, '0'),
    )
    assert.deepEqual(
      result.kbs.map((row: { name: string }) => row.name),
      names,
    )
    assert.equal(new Set(result.kbs.map((row: { id: string }) => row.id)).size, names.length)
    const requests = datasetRequests.slice(before)
    assert.deepEqual(
      requests.map((params) => Number(params.get('page'))),
      expected,
    )
    for (const params of requests) {
      assert.equal(params.get('page_size'), '100')
      assert.equal(params.get('keywords'), keywords)
      assert.equal(params.get('parser_id'), parser ?? null)
      assert.deepEqual(params.getAll('owner_ids'), [owner, owner])
      assert.equal(params.get('orderby'), 'update_time')
      assert.equal(params.get('desc'), 'false')
    }
  }
  const requested = ids.slice(0, 205).reverse()
  const start = datasetRequests.length
  const selected = await knowledgeAPI.knowledgeBase.byIds([...requested, requested[10].toUpperCase()])
  assert.deepEqual(selected.map((item: { id: string }) => item.id), requested)
  assert.deepEqual(
    selected.map((item: { name: string }) => item.name),
    requested.map((id) => 'window-fixture ' + String(ids.indexOf(id)).padStart(3, '0')),
  )
  const requests = datasetRequests.slice(start)
  const selection_sizes = requests.map((query) => query.getAll('ids').length)
  assert.deepEqual(selection_sizes, [100, 100, 5])
  assert.deepEqual(requests.flatMap((query) => query.getAll('ids')), requested)
  for (const query of requests) {
    assert.equal(query.get('page'), '1')
    assert.equal(Number(query.get('page_size')), query.getAll('ids').length)
    assert.equal(query.has('id'), false)
  }
  let denied_selections = 0
  for (const denied of ids.slice(205)) {
    const before = datasetRequests.length
    const mixed = [...requested.slice(0, 101), denied]
    await assert.rejects(
      () => knowledgeAPI.knowledgeBase.byIds(mixed),
      (error) => error instanceof APIError && error.code === '102',
    )
    const attempted = datasetRequests.slice(before)
    assert.equal(attempted.length, 2)
    assert.deepEqual(attempted.flatMap((query) => query.getAll('ids')), mixed)
    denied_selections++
  }
  const chunks = new Set<string>()
  const chunk_pages: number[] = []
  for (const page of [1, 2, 3]) {
    const result = await knowledgeDocumentAPI.listChunks({
      kb_id,
      doc_id,
      keywords: '  contract  ',
      page,
      size: 2,
    })
    assert.equal(result.total, 5)
    chunk_pages.push(result.chunks.length)
    for (const row of result.chunks) {
      chunks.add(row.chunk_id)
      assert.equal(row.doc_id, doc_id)
      assert.equal(row.content_with_weight, rawContents.get(row.chunk_id))
      assert.match(row.content_with_weight, /contract/)
    }
  }
  assert.equal(chunks.size, 5)
  const blank = await knowledgeDocumentAPI.listChunks({ kb_id, doc_id, keywords: '   ' })
  assert.equal(blank.total, 5)
  assert.deepEqual(new Set(blank.chunks.map((row: { chunk_id: string }) => row.chunk_id)), chunks)
  console.log(JSON.stringify({ totals, chunk_pages, selection_sizes, denied_selections, requests: datasetRequests.length }))
} finally {
  globalThis.fetch = originalFetch
}
