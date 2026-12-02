# LogLens container image.
#
#   docker build -t loglens .                     # lean runtime image (API server)
#   docker run --rm -p 8000:8000 -v loglens-data:/data loglens
#   # -> http://localhost:8000/docs
#
#   docker build --target build -t loglens-dev .  # build + test image
#   docker run --rm loglens-dev make test         # C tests (+ASan) and the Python suite
#
# The native library is compiled INSIDE the image for the image's own CPU architecture (x86-64 or arm64),
# so the same Dockerfile works on Intel machines and Apple-silicon Macs.

# ---- build stage: compiler, make, test dependencies ---------------------------------------------------------------
FROM python:3.12-slim-bookworm AS build
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev make \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir fastapi uvicorn python-multipart pytest httpx
WORKDIR /app
COPY Makefile pyproject.toml ./
COPY native ./native
COPY python ./python
COPY fixtures ./fixtures
COPY tests ./tests
RUN make all

# ---- runtime stage: no compiler, non-root user --------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime
RUN pip install --no-cache-dir fastapi uvicorn python-multipart \
 && useradd --system --uid 10001 --home-dir /app loglens \
 && mkdir /data && chown loglens /data
WORKDIR /app
# Same relative layout as the repository: the Python loader looks for <repo>/build/libloglens.so and the benchmark
# harness for <repo>/build/loglens.
COPY --from=build /app/python ./python
COPY --from=build /app/build/libloglens.so ./build/libloglens.so
COPY --from=build /app/build/loglens ./build/loglens
COPY fixtures ./fixtures
ENV PYTHONPATH=/app/python \
    PYTHONUNBUFFERED=1 \
    LOGLENS_DATA_DIR=/data
VOLUME /data
USER loglens
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"
CMD ["uvicorn", "loglens.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
