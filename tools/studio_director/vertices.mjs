// Offline cross-check for GameDirector role-bounds-v1. Preserve the original
// review. Project posed vertices, not the corners of an axis-aligned box.
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import * as THREE from 'three'
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js'
import { GLTFAnimationPointerExtension } from '@needle-tools/three-animation-pointer'

const [stage, measured, proof] = process.argv.slice(2)
const read = (...path) => JSON.parse(readFileSync(join(...path), 'utf8'))
const hash = (data) => createHash('sha256').update(data).digest('hex')
const checked = read(proof)
function verified(path, expected) {
  const data = readFileSync(path)
  assert.equal(hash(data), expected, 'Re-run compare for the selected sources')
  return JSON.parse(data.toString('utf8'))
}
const clock = verified(
  join(stage, 'adapter', 'clock.json'),
  checked.clockSha256,
)
const rows = verified(join(measured, 'measure.json'), checked.measurementSha256)
assert.equal(checked.schema, 'studio-gd-proof/1')
assert.equal(checked.view, 'source')
assert.equal(clock.checkView, false)
assert.equal(clock.source, checked.source)
assert.equal(checked.timelineSha256, rows.timelineSha256)
assert.equal(checked.manifestSha256, rows.manifestSha256)
assert.equal(
  rows.authoredTimelineSha256,
  hash(readFileSync(join(stage, 'timeline.json'))),
)
assert(clock.fps === 24 && rows.fps === clock.fps && checked.fps === clock.fps)
assert(
  clock.count === rows.rows.length &&
    checked.frames === clock.count &&
    clock.count > 0 &&
    clock.count <= 1152,
)
assert(clock.shots.length > 0 && clock.shots.length <= 8)

function surfaces(scene, hasProp) {
  const parts = []
  let skinned = 0,
    vertices = 0
  scene.traverseVisible((obj) => {
    if (!obj.isSkinnedMesh) return
    const { skinIndex, skinWeight, position } = obj.geometry.attributes
    // Match the editor's head-weight threshold but use every eligible vertex.
    const head = obj.skeleton.bones.findIndex((b) => b.name === 'Head')
    assert(head >= 0)
    const mask = new Uint8Array(position.count)
    for (let i = 0; i < position.count; i++)
      for (let j = 0; j < 4; j++) {
        if (
          skinIndex.getComponent(i, j) === head &&
          skinWeight.getComponent(i, j) >= 0.45
        )
          mask[i] = 1
      }
    skinned++
    vertices += position.count
    parts.push({ obj, mask, role: 'performer' })
  })
  if (hasProp) {
    const prop = scene.getObjectByName('Armillary')
    assert(prop && prop.visible)
    prop.traverseVisible((obj) => {
      if (obj.isMesh) parts.push({ obj, role: 'prop' })
    })
  }
  return { parts, skinned, vertices }
}
function region() {
  return {
    left: Infinity,
    right: Infinity,
    top: Infinity,
    bottom: Infinity,
    count: 0,
  }
}
function probe(r, v) {
  r.left = Math.min(r.left, (v.x + 1) / 2)
  r.right = Math.min(r.right, (1 - v.x) / 2)
  r.top = Math.min(r.top, (1 - v.y) / 2)
  r.bottom = Math.min(r.bottom, (1 + v.y) / 2)
  r.count++
}
function checkView(row, cam) {
  const position = new THREE.Vector3()
  cam.getWorldPosition(position)
  const view = row.camera
  assert(position.distanceTo(new THREE.Vector3(...view.position)) < 1e-6)
  for (const [key, axis] of [
    ['forward', [0, 0, -1]],
    ['up', [0, 1, 0]],
    ['right', [1, 0, 0]],
  ]) {
    const v = new THREE.Vector3(...axis).transformDirection(cam.matrixWorld)
    assert(v.distanceTo(new THREE.Vector3(...view[key])) < 1e-6)
  }
  assert(
    Math.abs(cam.fov - view.fov) < 1e-5 &&
      Math.abs(cam.aspect - view.aspect) < 1e-6,
  )
}
async function project(shot) {
  assert(/^S0[1-8]$/.test(shot.key))
  assert(
    shot.first >= 0 &&
      shot.count > 0 &&
      shot.first + shot.count <= shot.frames &&
      shot.frames <= 144,
  )
  const data = readFileSync(join(stage, 'adapter', shot.key + '.glb'))
  assert.equal(hash(data), shot.digest)
  const manager = new THREE.LoadingManager()
  manager.setURLModifier(() => {
    throw Error('External resource in verified scene')
  })
  const loader = new GLTFLoader(manager).register(
    (p) => new GLTFAnimationPointerExtension(p),
  )
  const {
    scene,
    animations: [clip],
    cameras: [cam],
  } = await loader.parseAsync(
    data.buffer.slice(data.byteOffset, data.byteOffset + data.length),
    '',
  )
  const mixer = new THREE.AnimationMixer(scene)
  const action = mixer.clipAction(clip).setLoop(THREE.LoopOnce, 1)
  action.clampWhenFinished = true
  action.play()
  const { parts, skinned, vertices } = surfaces(scene, shot.prop)
  assert(skinned === shot.parts && vertices === shot.vertices)
  const v = new THREE.Vector3(),
    projection = new THREE.Matrix4()
  for (let i = 0; i < shot.count; i++) {
    const frame = shot.start + i,
      local = shot.first + i,
      row = rows.rows[frame]
    assert.equal(frame, results.length)
    assert.equal(row.frame, frame)
    mixer.setTime(local / clock.fps)
    cam.updateProjectionMatrix()
    scene.updateMatrixWorld(true)
    checkView(row, cam)
    projection.multiplyMatrices(cam.projectionMatrix, cam.matrixWorldInverse)
    const extents = { performer: region(), head: region() }
    if (shot.prop) extents.prop = region()
    for (const { obj, role, mask } of parts) {
      const count = obj.geometry.attributes.position.count
      for (let n = 0; n < count; n++) {
        obj
          .getVertexPosition(n, v)
          .applyMatrix4(obj.matrixWorld)
          .applyMatrix4(projection)
        assert(
          Number.isFinite(v.x) && Number.isFinite(v.y) && v.z >= -1 && v.z <= 1,
          'Depth clipping needs manual inspection',
        )
        probe(extents[role], v)
        if (mask?.[n]) probe(extents.head, v)
      }
    }
    const summary = {}
    for (const [role, rect] of Object.entries(extents)) {
      const { left, right, top, bottom, count } = rect
      assert(count > 0)
      const side = Math.min(left, right)
      summary[role] = { ...rect, side, clearance: Math.min(side, top, bottom) }
      if (role === 'head') continue
      const reported = row.composition.roles.find((x) => x.role === role)
      assert.equal(reported?.state, 'in-front')
      const box = reported.rect
      assert(box?.length === 4)
      assert(
        box[0] <= left + 1e-5 &&
          box[2] >= 1 - right - 1e-5 &&
          box[1] <= bottom + 1e-5 &&
          box[3] >= 1 - top - 1e-5,
      )
      summary[role].boxSide = Math.min(box[0], 1 - box[2])
    }
    results.push({ frame, shot: shot.key, sourceFrame: local, ...summary })
  }
}
// Fractions relative to each dimension, independent of the output pixels.
const results = []
for (const shot of clock.shots) await project(shot)
assert.equal(results.length, clock.count)
console.log(
  JSON.stringify({
    schema: 'studio-gd-vertices/1',
    view: 'source',
    source: clock.source,
    measurementSha256: checked.measurementSha256,
    frames: results.length,
    fps: clock.fps,
    three: THREE.REVISION,
    results,
  }),
)
