FROM node:24-alpine@sha256:c20202e30389495313c0525dea9595a486ff2b09dda6bdf40bf95706e2498a54
WORKDIR /app
COPY service/ service/
COPY zk/ zk/
COPY LICENSE .
RUN mkdir /data /checkpoint && chown node:node /data /checkpoint
ENV AXON_SERVICE_MODE=secure AXON_LISTEN=0.0.0.0 AXON_ERASURE_CHECKPOINT=/checkpoint/erasure.sqlite
USER node
CMD ["node", "service/server.mjs"]
