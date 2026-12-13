# syntax=docker/dockerfile:1
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS engine
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake g++ libleptonica-dev ninja-build pkg-config
ADD --checksum=sha256:b02cf6f37cfc95be5bf7e4b2d39e51997b1ac41f7beb4e2bd16777bb67561c79 \
    https://codeload.github.com/tesseract-ocr/tesseract/tar.gz/refs/tags/5.5.5 /tmp/tesseract.tar.gz
WORKDIR /src
RUN tar xzf /tmp/tesseract.tar.gz --strip-components=1 && \
    cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DBUILD_TRAINING_TOOLS=OFF -DBUILD_SHARED_LIBS=OFF -DENABLE_NATIVE=OFF \
    -DDISABLE_CURL=ON -DDISABLE_ARCHIVE=ON -DGRAPHICS_DISABLED=ON \
    -DOPENMP_BUILD=OFF -DENABLE_UNITY_BUILD=ON && \
    cmake --build build --parallel 3 --target tesseract && \
    strip build/bin/tesseract && build/bin/tesseract --version | grep 'tesseract 5.5.5'

FROM python:3.15.3-slim-trixie@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    TESSDATA_PREFIX=/opt/tessdata OMP_THREAD_LIMIT=1
RUN apt-get update && apt-get -y upgrade && \
    apt-get install -y --no-install-recommends libleptonica6 fonts-dejavu-core && \
    rm -rf /var/lib/apt/lists/*
COPY --from=engine /src/build/bin/tesseract /usr/local/bin/tesseract
COPY --from=engine /src/LICENSE /usr/share/licenses/tesseract/LICENSE
ADD --chmod=0644 --checksum=sha256:19d219bbb6672c869d20a9636c6816a81eb9a71796cb93ebe0cb1530e2cdb22d \
    https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd/deu.traineddata /opt/tessdata/
ADD --chmod=0644 --checksum=sha256:7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2 \
    https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd/eng.traineddata /opt/tessdata/
ADD --chmod=0644 --checksum=sha256:cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30 \
    https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd/LICENSE /usr/share/licenses/tessdata_fast/
RUN chmod 0755 /opt/tessdata /usr/share/licenses/tessdata_fast

FROM runtime AS skill
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027,source=/uv,target=/bin/uv \
    uv sync --locked --no-dev --no-install-project --no-build --no-python-downloads --no-cache && \
    uv pip check && python -m pip uninstall -y pip
ENV PATH="/app/.venv/bin:$PATH"
COPY main.py documents.py .
USER 10001:10001
RUN tesseract --version | grep 'tesseract 5.5.5' && \
    test -r /opt/tessdata/deu.traineddata && test -r /opt/tessdata/eng.traineddata
EXPOSE 8000
CMD ["python", "main.py"]
