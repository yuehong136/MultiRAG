import React, { useLayoutEffect, useRef } from 'react'
import {
  AbsoluteFill,
  Composition,
  registerRoot,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion'
import * as T from 'three'

type Controls = {
  palette: 'brass' | 'jade'
  layers: { pivot: { x: number; y: number; angle: number } }[]
}
const TAU = Math.PI * 2

function build(canvas: HTMLCanvasElement, { palette, layers }: Controls) {
  const { x, y, angle } = layers[0].pivot
  const tilt = (T.MathUtils.clamp(angle, -70, 70) * Math.PI) / 180
  const jade = palette === 'jade'
  const renderer = new T.WebGLRenderer({
    canvas,
    antialias: true,
    alpha: false,
    preserveDrawingBuffer: true,
    powerPreference: 'low-power',
  })
  renderer.setSize(canvas.width, canvas.height, false)
  renderer.toneMapping = T.ACESFilmicToneMapping
  renderer.toneMappingExposure = 0.84
  const scene = new T.Scene()
  scene.background = new T.Color('#061520')
  scene.fog = new T.FogExp2('#0a2632', 0.032)
  const camera = new T.PerspectiveCamera(
    31,
    canvas.width / canvas.height,
    0.1,
    60,
  )
  const gold = new T.MeshStandardMaterial({
    color: jade ? '#90efce' : '#edaa55',
    metalness: 0.92,
    roughness: 0.23,
  })
  const satin = new T.MeshStandardMaterial({
    color: jade ? '#4f9e93' : '#b9723d',
    metalness: 0.85,
    roughness: 0.38,
  })
  const edge = new T.MeshStandardMaterial({
    color: jade ? '#cbf4d9' : '#ffd08b',
    metalness: 0.82,
    roughness: 0.17,
  })
  const metal = new T.MeshStandardMaterial({
    color: '#35475d',
    metalness: 0.82,
    roughness: 0.3,
  })
  const enamel = new T.MeshStandardMaterial({
    color: jade ? '#075053' : '#083756',
    metalness: 0.24,
    roughness: 0.25,
  })
  const gem = new T.MeshStandardMaterial({
    color: '#79f3e4',
    metalness: 0.3,
    roughness: 0.12,
    emissive: '#1a8675',
    emissiveIntensity: 0.45,
  })
  const ruby = new T.MeshStandardMaterial({
    color: '#f65a39',
    roughness: 0.21,
    metalness: 0.32,
    emissive: '#711404',
  })

  // The reflections come from wide studio lights in a procedural HDR panorama.
  const hdr = new Float32Array(256 * 128 * 4)
  for (let row = 0; row < 128; row++)
    for (let col = 0; col < 256; col++) {
      const u = col / 256,
        v = row / 128
      const lamp = (cx: number, cy: number, w: number, h: number) =>
        Math.exp(-(((u - cx) / w) ** 8 + ((v - cy) / h) ** 8))
      const key =
        lamp(0.63, 0.68, 0.13, 0.1) * 5 + lamp(0.16, 0.41, 0.022, 0.29) * 2
      const cool = lamp(0.89, 0.52, 0.062, 0.25) * 4
      const warm = lamp(0.37, 0.34, 0.035, 0.08) * 6
      hdr.set(
        [
          0.17 + key + warm + cool * 0.34,
          0.22 + key + warm * 0.6 + cool * 0.8,
          0.31 + key + warm * 0.21 + cool,
          1,
        ],
        4 * (row * 256 + col),
      )
    }
  const env = new T.DataTexture(hdr, 256, 128, T.RGBAFormat, T.FloatType)
  env.mapping = T.EquirectangularReflectionMapping
  env.needsUpdate = true
  scene.environment = env
  const light = (color: string, gain: number, p: number[]) => {
    const sun = new T.DirectionalLight(color, gain)
    sun.position.set(p[0], p[1], p[2])
    scene.add(sun)
  }
  light('#fff0d5', 2.1, [-4, 6, 5])
  light('#48cdeb', 2.4, [3, 1, -2])
  light('#ffb467', 1.2, [2, -4, 1])
  const group = (parent: T.Object3D) => {
    const g = new T.Group()
    parent.add(g)
    return g
  }
  const mesh = (
    parent: T.Object3D,
    geo: T.BufferGeometry,
    material: T.Material,
  ) => {
    const m = new T.Mesh(geo, material)
    parent.add(m)
    return m
  }
  const hoop = (parent: T.Object3D, r: number, wire: number, mat: T.Material) =>
    mesh(parent, new T.TorusGeometry(r, wire, 12, 128), mat)
  const ball = (parent: T.Object3D, r: number, mat: T.Material) =>
    mesh(parent, new T.SphereGeometry(r, 32, 20), mat)
  const axle = (parent: T.Object3D, r: number, h: number, mat: T.Material) =>
    mesh(parent, new T.CylinderGeometry(r, r, h, 36), mat)
  const band = (
    parent: T.Object3D,
    radius: number,
    depth: number,
    mat: T.Material,
  ) => {
    const root = group(parent)
    const shell = new T.CylinderGeometry(radius, radius, depth, 160, 1, true)
    const facing = mesh(root, shell, mat)
    facing.rotation.x = Math.PI / 2
    const inside = mesh(root, shell, metal)
    inside.rotation.x = Math.PI / 2
    inside.material.side = T.BackSide
    for (const sign of [-1, 1])
      hoop(root, radius, 0.022, edge).position.z = (sign * depth) / 2
    return root
  }
  const marks = (
    parent: T.Object3D,
    n: number,
    radius: number,
    face: number,
  ) => {
    const ticks = new T.InstancedMesh(new T.BoxGeometry(1, 1, 1), edge, n)
    const marker = new T.Object3D()
    for (let i = 0; i < n; i++) {
      const a = (i * TAU) / n
      const d = i % 12 === 0 ? 0.125 : i % 3 === 0 ? 0.073 : 0.034
      marker.position.set(
        Math.sin(a) * (radius - d * 0.5),
        Math.cos(a) * (radius - d * 0.5),
        face,
      )
      marker.rotation.z = -a
      marker.scale.set(i % 12 === 0 ? 0.018 : 0.009, d, 0.012)
      marker.updateMatrix()
      ticks.setMatrixAt(i, marker.matrix)
    }
    parent.add(ticks)
  }

  const world = group(scene)
  const base = group(world)
  for (const [r, h, height] of [
    [1.15, 0.095, -1.87],
    [1.02, 0.08, -1.79],
    [0.88, 0.07, -1.72],
  ]) {
    axle(base, r, h, enamel).position.y = height
    const lip = hoop(base, r, 0.019, gold)
    lip.rotation.x = Math.PI / 2
    lip.position.y = height + h * 0.4
  }
  const dial = group(base)
  dial.position.y = -1.678
  dial.rotation.x = -Math.PI / 2
  marks(dial, 120, 0.831, 0)
  for (const r of [0.321, 0.348, 0.617, 0.856]) hoop(dial, r, 0.006, satin)
  axle(base, 0.27, 0.07, metal).position.y = -1.655
  axle(base, 0.14, 0.24, satin).position.y = -1.59
  ball(base, 0.2, edge).position.y = -1.51
  const cage = group(world)
  cage.position.y = 0.095
  const frame = band(cage, 1.57, 0.19, satin)
  const face = mesh(frame, new T.RingGeometry(1.426, 1.565, 176), enamel)
  face.material = face.material.clone()
  face.material.side = T.DoubleSide
  face.position.z = 0.09
  hoop(frame, 1.423, 0.015, gold).position.z = 0.09
  marks(frame, 144, 1.551, 0.096)
  for (let i = 0; i < 12; i++) {
    const a = (TAU * i) / 12
    const stud = mesh(
      frame,
      new T.OctahedronGeometry(i % 3 === 0 ? 0.082 : 0.044),
      i % 3 === 0 ? gem : edge,
    )
    stud.position.set(Math.sin(a) * 1.58, Math.cos(a) * 1.58, 0.1)
    stud.rotation.z = -a
  }
  const cradle = group(cage)
  cradle.rotation.z = tilt
  for (const sign of [-1, 1]) {
    axle(cradle, 0.064, 0.32, satin).position.y = sign * 1.445
    ball(cradle, 0.105, gold).position.y = sign * 1.35
  }
  const spindle = group(cradle)
  band(spindle, 1.303, 0.109, gold)
  hoop(spindle, 1.23, 0.013, satin)
  const equator = band(spindle, 1.134, 0.14, enamel)
  equator.rotation.x = Math.PI * 0.5
  const meridian = hoop(spindle, 1.04, 0.022, edge)
  meridian.rotation.y = Math.PI * 0.5
  const system = group(spindle)
  system.rotation.z = -0.38
  axle(system, 0.016, 2.26, gold)
  for (const s of [-1, 1]) {
    ball(system, 0.072, ruby).position.y = s * 1.03
    const arrow = mesh(system, new T.ConeGeometry(0.067, 0.208, 8), edge)
    arrow.rotation.z = s === 1 ? 0 : Math.PI
    arrow.position.y = s * 0.78
  }
  const globe = group(system)
  ball(globe, 0.517, enamel)
  for (let i = 0; i < 8; i++)
    hoop(globe, 0.521, 0.006, gold).rotation.y = (i * Math.PI) / 8
  for (let i = -3; i <= 3; i++) {
    const a = (i * Math.PI) / 8
    const circle = hoop(
      globe,
      0.523 * Math.cos(a),
      i === 0 ? 0.017 : 0.007,
      edge,
    )
    circle.rotation.x = Math.PI / 2
    circle.position.y = 0.523 * Math.sin(a)
  }
  const drive = group(globe)
  drive.rotation.z = 0.27
  hoop(drive, 0.544, 0.014, edge)
  for (let i = 0; i < 14; i++) {
    const a = (TAU * i) / 14
    const x = 0.545 * Math.cos(a)
    const y = 0.545 * Math.sin(a)
    ball(drive, 0.022, i % 2 === 0 ? gem : ruby).position.set(x, y, 0)
  }
  const carriage = group(system)
  carriage.rotation.x = 0.76
  hoop(carriage, 0.849, 0.012, gold)
  const satellite = group(carriage)
  ball(satellite, 0.11, ruby).position.x = 0.849
  ball(satellite, 0.065, gem).position.x = -0.849
  // A stationary star field makes turns and changes of elevation easy to see.
  let seed = 6142
  const rng = () => (seed = (seed * 16807) % 2147483647) / 2147483647
  const dust = new T.BufferGeometry()
  const pts = Array.from({ length: 1200 }, () => [
    (rng() - 0.5) * 24,
    (rng() - 0.5) * 15,
    -3 - rng() * 11,
  ])
  dust.setAttribute('position', new T.Float32BufferAttribute(pts.flat(), 3))
  scene.add(
    new T.Points(
      dust,
      new T.PointsMaterial({
        color: '#b0d8dd',
        size: 0.026,
        transparent: true,
        opacity: 0.68,
      }),
    ),
  )
  const floor = mesh(
    scene,
    new T.PlaneGeometry(55, 55),
    new T.ShaderMaterial({
      transparent: true,
      depthWrite: false,
      vertexShader:
        'varying vec2 p;void main(){p=position.xy;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}',
      fragmentShader: `varying vec2 p;
        void main(){
          float halo = exp(-dot(p*vec2(.38,.62),p*vec2(.38,.62)));
          float r = length(p);
          float turn = 1.-smoothstep(.0,7.,p.y);
          float ring = .14*(1.-smoothstep(.0,.019,abs(r-1.88)))+.06*(1.-smoothstep(.0,.023,abs(r-1.99)));
          vec3 color = vec3(.025,.081,.113)+vec3(.036,.119,.137)*halo+ring*vec3(.65,.91,1.);
          gl_FragColor=vec4(color,turn);
        }`,
    }),
  )
  floor.rotation.x = -Math.PI / 2
  floor.position.y = -1.922
  floor.renderOrder = -1
  const shadow = mesh(
    scene,
    new T.CircleGeometry(1, 64),
    new T.ShaderMaterial({
      transparent: true,
      depthWrite: false,
      vertexShader:
        'varying vec2 p;void main(){p=position.xy;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}',
      fragmentShader:
        'varying vec2 p;void main(){gl_FragColor=vec4(.003,.008,.01,1.-smoothstep(.13,1.,length(p)));}',
    }),
  )
  shadow.rotation.x = -Math.PI / 2
  shadow.position.y = -1.92
  shadow.scale.set(2.6, 1.85, 1)
  camera.position.set(0.7 + (x - 500) * 0.002, 1.48 + (500 - y) * 0.0016, 8.91)
  camera.lookAt(0, -0.17, 0)
  return {
    paint(t: number) {
      world.rotation.y = 0.36 * Math.cos(t + 0.4)
      spindle.rotation.y = t + 0.45
      globe.rotation.y = -2 * t
      satellite.rotation.z = 2 * t + 0.5
      renderer.render(scene, camera)
    },
    dispose() {
      scene.traverse((o) => {
        if (o instanceof T.Mesh || o instanceof T.Points) {
          o.geometry.dispose()
          o.material.dispose()
        }
      })
      env.dispose()
      renderer.dispose()
    },
  }
}

function Instrument(props: Controls) {
  const frame = useCurrentFrame()
  const { durationInFrames } = useVideoConfig()
  const canvas = useRef<HTMLCanvasElement>(null)
  const model = useRef<ReturnType<typeof build> | null>(null)
  useLayoutEffect(() => {
    const g = build(canvas.current!, props)
    model.current = g
    return () => {
      model.current = null
      g.dispose()
    }
  }, [])
  useLayoutEffect(
    () => model.current?.paint((TAU * frame) / durationInFrames),
    [frame, durationInFrames],
  )
  return (
    <AbsoluteFill>
      <canvas ref={canvas} width={960} height={540} />
    </AbsoluteFill>
  )
}
function Root() {
  return (
    <Composition
      id="Instrument"
      component={Instrument}
      fps={24}
      width={960}
      height={540}
      durationInFrames={72}
    />
  )
}
registerRoot(Root)
