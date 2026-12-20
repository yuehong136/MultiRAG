/** Use the pinned Web API to read and delete one authorized RAPTOR tab. */
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'

let input = ''
for await (const part of process.stdin) input += part
const { base, token, dataset, doc } = JSON.parse(input)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const load = (name: string) =>
  import(pathToFileURL(process.env.WEB_COMPLETION_CHECKOUT + '/src/api/' + name + '.ts').href)
const { apiClient } = await load('client')
const { knowledgeRestConfig } = await load('knowledge-config')
knowledgeRestConfig.baseURL = base + '/api'
apiClient.setAuthToken(token)
const { compilationAPI: api, RAPTOR_DATASET_DOC } = await load('knowledge-compilation')
for (const target of [doc, RAPTOR_DATASET_DOC]) {
  const { templates } = await api.structure(dataset, target)
  assert.equal(templates.length, 1)
  assert.equal(templates[0].template_id, 'raptor')
  assert.equal(templates[0].entities[0].name, 'Summary ' + target)
  await api.deleteRaptorTree(dataset, target)
  assert.deepEqual((await api.structure(dataset, target)).templates, [])
}
console.log('RAPTOR consumer passed')
