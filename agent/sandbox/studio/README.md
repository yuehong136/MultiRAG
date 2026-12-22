# Studio media evaluation

Two original packages demonstrate how to test a drawing and a moving prop against a
Studio board. Import **one** directory from [examples](examples) at a time. Review
the two files as data. Both packages require a manual choice. Import, activation
and a successful previous run confer no execution permission.

* [lan-registration](examples/lan-registration/SKILL.md) uses Python and Pillow
  to plot a selected pivot and visible rectangles on a 1280 × 720 PNG.
* [lan-orrery](examples/lan-orrery/SKILL.md) uses React, Three.js and Remotion
  to render a new armillary model in 3D. The artifact is a flattened 960 × 540
  silent H.264 clip at 24 fps for 72 frames. Only the selected layer's geometry
  is supplied. There is no source bitmap, editable mesh or skeleton in the MP4.

## Image

Check [Remotion eligibility](https://www.remotion.dev/docs/license) before
building, running or distributing. The example is for evaluation. Building an
image does not enable a commercial rendering service.

From the repository root, build on a dedicated Linux Docker host with cgroup v2.
The only build context is [image](image), with an explicit allowlist. Build in
a disposable environment without application credentials, mounts or package
scripts. The build needs the official Node image, signed Debian packages and the
locked npm registry artifacts. There is no dependency installation at run time.

```sh
docker build --provenance=false -t cairvo-local/studio-eval agent/sandbox/studio/image
docker image inspect --format '{{.Id}}' cairvo-local/studio-eval
```

The base image uses a manifest digest. npm integrity hashes are in the lockfile.
Debian security updates may change builds. Review and pin the **resulting image
ID** and exact package digests per installation. Do not use floating tags for jobs.
The probe reports the lockfile hash and installed versions. A different image
or edited package requires a new review. Never import the example entrypoints
as local modules or run them directly from the API or a user workspace.

The image enforces a non-root user, read-only root, disabled capabilities,
seccomp, isolated network, constrained tmpfs and cgroups. A second fresh
invocation with no package mount decodes and rewrites one size-bounded file.
Only this second output is eligible for preview. No raw generated files,
additional streams or program logs are stored.
