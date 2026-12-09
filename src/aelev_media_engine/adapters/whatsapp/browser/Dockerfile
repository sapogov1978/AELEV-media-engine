FROM node:24.14.0-bookworm-slim@sha256:d8e448a56fc63242f70026718378bd4b00f8c82e78d20eefb199224a4d8e33d8
WORKDIR /srv/whatsapp-web
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts \
 && node node_modules/playwright-core/cli.js install --with-deps --no-shell chromium \
 && install -d -m 0700 -o node -g node /data \
 && rm -rf /var/lib/apt/lists/*
RUN apt-get update && apt-get install -y --no-install-recommends xauth tini && rm -rf /var/lib/apt/lists/*
COPY *.mjs ./
USER node
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "-g", "--"]
CMD ["xvfb-run", "--auto-servernum", "node", "server.mjs"]
