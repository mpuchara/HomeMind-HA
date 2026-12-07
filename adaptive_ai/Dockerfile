ARG BUILD_VERSION=0.16.0
ARG BUILD_ARCH=amd64
# Multi-platform base verified for the add-on SQLite baseline.
FROM python:3.13-alpine@sha256:9ef1a599f863231c3d91e941389bfdc4a2d6070557243d54df1a4e57015b960e
ARG BUILD_VERSION
ARG BUILD_ARCH
ENV ADAPTIVE_AI_BUILD_VERSION="${BUILD_VERSION}" \
    OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    NUMEXPR_NUM_THREADS=1
LABEL io.hass.version="${BUILD_VERSION}" io.hass.type="app" io.hass.arch="${BUILD_ARCH}"
WORKDIR /app
COPY src/ /app/
RUN python -m compileall -q /app \
    && pip install --no-cache-dir websockets==15.0.1 numpy==2.3.3 \
    && chmod +x /app/run.sh
EXPOSE 8099
CMD ["/app/run.sh"]
