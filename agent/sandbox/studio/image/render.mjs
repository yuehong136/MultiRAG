import { readFile } from 'node:fs/promises'
import { bundle } from '@remotion/bundler'
import { openBrowser, renderMedia, selectComposition } from '@remotion/renderer'

const inputProps = JSON.parse(await readFile('/input/spec.json', 'utf8'))
const serveUrl = await bundle({
  entryPoint: '/input/package/scripts/index.tsx',
  rootDir: '/runtime',
  outDir: '/tmp/bundle',
  enableCaching: false,
  webpackOverride: (config) => ({
    ...config,
    resolve: { ...config.resolve, modules: ['/runtime/node_modules'] },
  }),
})
const browserExecutable = '/usr/lib/chromium/chromium-headless-shell'
const chromiumOptions = {
  gl: 'swangle',
  disableWebSecurity: false,
  enableMultiProcessOnLinux: true,
}
const puppeteerInstance = await openBrowser('chrome', {
  browserExecutable,
  chromiumOptions,
})
try {
  const options = {
    serveUrl,
    inputProps,
    browserExecutable,
    chromiumOptions,
    puppeteerInstance,
    timeoutInMilliseconds: 18000,
  }
  const composition = await selectComposition({ ...options, id: 'Instrument' })
  if (
    composition.fps !== 24 ||
    composition.durationInFrames !== 72 ||
    composition.width !== 960 ||
    composition.height !== 540
  )
    throw new Error('Unsupported composition')
  await renderMedia({
    ...options,
    composition,
    codec: 'h264',
    pixelFormat: 'yuv420p',
    muted: true,
    crf: 17,
    imageFormat: 'png',
    concurrency: 1,
    offthreadVideoThreads: 1,
    disallowParallelEncoding: true,
    disableSharedMemoryCapture: true,
    ffmpegOverride: ({ args }) => [
      '-cpucount',
      '2',
      '-threads',
      '2',
      '-filter_threads',
      '1',
      ...args,
    ],
    outputLocation: '/out/turn.mp4',
    overwrite: false,
  })
} finally {
  await puppeteerInstance.close({ silent: true })
}
