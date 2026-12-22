ARG BASE=public.ecr.aws/docker/library/node@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202
FROM ${BASE} AS system
ARG DEBIAN_MIRROR=https://deb.debian.org
RUN set -eu; \
  node -e "process.stdout.write(require('node:tls').rootCertificates.join('\\n'))" > /tmp/roots.pem; \
  rm -f /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources; \
  printf 'deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] %s/debian bookworm main\ndeb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] %s/debian-security bookworm-security main\n' "$DEBIAN_MIRROR" "$DEBIAN_MIRROR" > /etc/apt/sources.list; \
  printf 'Acquire::https::CaInfo "/tmp/roots.pem";\nAcquire::Retries "2";\nAcquire::https::Timeout "18";\nAcquire::Languages "none";\n' > /etc/apt/apt.conf.d/99cairvo; \
  apt-get update -o APT::Update::Error-Mode=any; \
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 python3-pil chromium-headless-shell ffmpeg ca-certificates fonts-dejavu-core; \
  rm -f /etc/apt/apt.conf.d/99cairvo /tmp/roots.pem; \
  rm -rf /var/lib/apt/lists/*; \
  /usr/bin/python3 -Ic 'from PIL import Image'; \
  /usr/bin/chromium-headless-shell --version; \
  ffprobe -version | head -1
WORKDIR /runtime
COPY --chmod=0444 package.json package-lock.json ./
RUN npm ci --ignore-scripts --omit=dev --no-fund --no-audit && npm cache clean --force
COPY --chmod=0444 render.mjs job.py ./
USER 65532:65532
ENTRYPOINT ["/usr/bin/python3", "-I", "-B", "/runtime/job.py"]
