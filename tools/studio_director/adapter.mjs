// GameDirector Three adapter. Only immutable Studio outputs are mounted.
// No prompt text, arbitrary modules, device APIs or paths enter the frame loop.
import * as THREE from 'three'
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js'
import { GLTFAnimationPointerExtension } from './pointer.js'

const clock = await fetch(new URL('clock.json', import.meta.url)).then((resp) =>
  resp.json(),
)
function check(ok) {
  if (!ok) throw new Error('Invalid Studio frame or scene')
}

async function load(shot) {
  check(/^S0[1-8]$/.test(shot.key))
  const url = new URL(shot.key + '.glb', import.meta.url)
  const data = await fetch(url).then((r) => r.arrayBuffer())
  const actual = new Uint8Array(await crypto.subtle.digest('SHA-256', data))
  check(
    Array.from(actual, (n) => n.toString(16).padStart(2, '0')).join('') ===
      shot.digest,
  )
  const manager = new THREE.LoadingManager()
  manager.setURLModifier(() => {
    throw new Error('External request in offline scene')
  })
  const gltf = await new GLTFLoader(manager)
    .register((parser) => new GLTFAnimationPointerExtension(parser))
    .parseAsync(data, '')
  const {
    scene,
    animations: [clip],
    cameras: [camera],
  } = gltf
  const actor = new THREE.Group()
  const skin = []
  let bones = 0,
    vertices = 0
  scene.traverse((item) => {
    // KHR_lights_punctual has no Blender area lights. Match the Web stage's
    // point-light scale and evaluate its four studio fixtures separately.
    if (item.isPointLight) {
      item.intensity = 0.08
      item.distance = 1.45
    }
    if (item.isMesh && item.name.startsWith('Horizon')) {
      const surface = item.material
      item.material = new THREE.MeshBasicMaterial({
        color: surface.color,
        side: THREE.DoubleSide,
      })
      surface.dispose()
    }
    if (item.isSkinnedMesh) {
      skin.push(item)
      vertices += item.geometry.attributes.position.count
    }
    if (item.isBone) bones++
  })
  check(
    camera?.isPerspectiveCamera &&
      clip &&
      bones === shot.bones &&
      skin.length === shot.parts &&
      vertices === shot.vertices,
  )
  const sky = new THREE.Mesh(
    new THREE.SphereGeometry(55, 32, 24),
    new THREE.ShaderMaterial({
      side: THREE.BackSide,
      depthWrite: false,
      uniforms: {
        zenith: {
          value: new THREE.Color(
            shot.neutral ? 0x728498 : shot.night ? 0x261739 : 0x14294e,
          ),
        },
        horizon: {
          value: new THREE.Color(
            shot.neutral ? 0xc6cbd3 : shot.night ? 0xdf876c : 0x6491a3,
          ),
        },
      },
      vertexShader:
        'varying float y; void main(){y=normalize(position).y; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}',
      fragmentShader: [
        'varying float y; uniform vec3 horizon,zenith; void main(){',
        'gl_FragColor=vec4(mix(horizon,zenith,smoothstep(0.035,0.32,y)),1.);',
        '#include <tonemapping_fragment>',
        '#include <colorspace_fragment>',
        '}',
      ].join('\n'),
    }),
  )
  sky.renderOrder = -1
  scene.add(actor, sky)
  for (const item of skin) {
    // Blender emits unparented, world-space skinned meshes. Keep scenery and
    // attachments outside the subject bounds used by gd review / gd measure.
    check(item.parent === scene)
    actor.add(item)
    item.frustumCulled = false
    item.castShadow = true
    item.receiveShadow = true
  }
  const prop = scene.getObjectByName('Armillary')
  check(!shot.prop || prop)
  const mixer = new THREE.AnimationMixer(scene)
  const action = mixer.clipAction(clip).setLoop(THREE.LoopOnce, 1)
  action.clampWhenFinished = true
  action.play()
  return {
    ...shot,
    scene,
    mixer,
    camera,
    actor,
    skin,
    prop: shot.prop ? prop : null,
  }
}

// Keep synchronous adapter.create deterministic. GD starts a fresh isolated
// presenter per take. All fetches are local and complete before gdReady.
const takes = await Promise.all(clock.shots.map(load))
const requested = new WeakMap()

export default {
  create() {
    const scene = new THREE.Scene()
    const key = new THREE.DirectionalLight(0xfff1df, 2)
    key.target.position.y = 1.14
    key.castShadow = true
    key.shadow.mapSize.set(1024, 1024)
    key.shadow.normalBias = 0.003
    key.shadow.bias = -0.00035
    Object.assign(key.shadow.camera, {
      near: 0.05,
      far: 9,
      left: -2.2,
      right: 2.2,
      bottom: -2.2,
      top: 2.2,
    })
    key.shadow.camera.updateProjectionMatrix()
    const rim = new THREE.DirectionalLight(0xffc380, 2)
    rim.position.set(-1.45, 1.36, -1.42)
    const bounce = new THREE.DirectionalLight(0xacdaff, 0.62)
    bounce.position.set(-1.36, 0.67, 1.75)
    const edge = new THREE.DirectionalLight(0x89c5ff, 2.15)
    edge.position.set(1.35, 1, -1.1)
    scene.add(
      key,
      key.target,
      rim,
      bounce,
      edge,
      new THREE.HemisphereLight(0xdceeff, 0x53484a, 0.67),
      new THREE.AmbientLight(0xfceada, 0.16),
    )
    for (const take of takes) {
      take.scene.visible = false
      scene.add(take.scene)
    }
    const first = takes[0]
    const roles = new Map([['performer', first.actor]])
    if (first.prop) roles.set('prop', first.prop)
    return { scene, roles, key, rim }
  },
  animate(role, { clip }) {
    if (clip) requested.set(role, clip)
  },
  evaluate(world, time) {
    const frame = Math.min(clock.count - 1, Math.floor(time * clock.fps + 1e-7))
    const src = takes.find(
      (item) => frame >= item.start && frame < item.start + item.count,
    )
    check(src)
    if (world.active !== src) {
      if (world.active) world.active.scene.visible = false
      src.scene.visible = true
      world.roles.set('performer', src.actor)
      if (src.prop) world.roles.set('prop', src.prop)
      else world.roles.delete('prop')
      world.active = src
    }
    const local = src.first + frame - src.start
    const [sun, power, edge] = src.lights[local]
    const azimuth = THREE.MathUtils.degToRad(sun)
    world.key.position.set(
      2.5 * Math.sin(azimuth),
      3.25,
      2.5 * Math.cos(azimuth),
    )
    world.key.intensity = (2.85 * power) / 100
    world.rim.intensity = (2.65 * edge) / 100
    world.rim.color.setHex(src.night ? 0xff925b : 0xffc380)
    src.mixer.setTime(local / clock.fps)
    // The GD shot resolver calls Box3.setFromObject once on entry. Three
    // caches that pose on each skinned mesh. Invalidate at animation time
    // so legacy centroids don't depend on where a range capture began.
    for (const mesh of src.skin) mesh.boundingBox = null
    src.camera.updateProjectionMatrix()
    src.scene.updateMatrixWorld(true)
    world.local = local
  },
  look(renderer, { world }) {
    renderer.shadowMap.type = THREE.PCFShadowMap
    renderer.toneMapping = THREE.NeutralToneMapping
    renderer.toneMappingExposure = 0.92
    return {
      setSize(width, height) {
        check(takes.every((t) => Math.abs(width / height - t.aspect) < 1e-5))
      },
      render(scene, camera) {
        const take = world.active
        check(requested.get(take.actor) === take.key)
        const view = take.camera
        check(
          Math.abs(
            THREE.MathUtils.degToRad(view.fov) - take.angles[world.local],
          ) < 2e-6,
        )
        // The presenter uses the scene's animated camera for rendering *and*
        // the exact same GD camera object for downstream role-bounds-v1.
        if (clock.checkView) {
          // Stable metric witness. Keep scale and axes even across cuts and
          // ranges, so root travel, foot sliding and arm reach stay visible.
          camera.position.set(0, 0.96, 5.25)
          camera.quaternion.identity()
          camera.fov = THREE.MathUtils.radToDeg(
            2 * Math.atan(1.16 / (5.25 * Math.min(1, take.aspect))),
          )
        } else {
          view.getWorldPosition(camera.position)
          view.getWorldQuaternion(camera.quaternion)
          camera.fov = view.fov
        }
        camera.near = view.near
        camera.far = view.far
        camera.updateProjectionMatrix()
        renderer.render(scene, camera)
      },
      dispose() {},
    }
  },
  dispose(world) {
    world.key.shadow.dispose()
    for (const t of takes) {
      t.mixer.stopAllAction()
      t.mixer.uncacheRoot(t.scene)
    }
  },
}
