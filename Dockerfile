FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser \
    && install -d -o appuser -g appuser -m 0700 /tmp/bi_analyst_runtime

COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

COPY pyproject.toml README.md app.py ./
COPY src/ ./src/
COPY examples/ ./examples/
# Only the config file: a local .streamlit/secrets.toml must never enter the image.
COPY .streamlit/config.toml ./.streamlit/config.toml

# Editable install keeps a single copy of the package next to /app/examples, which the
# API and UI resolve relative to the source tree.
RUN find src -depth \( -name __pycache__ -o -name '*.egg-info' \) -exec rm -rf {} + \
    && pip install --no-cache-dir --no-deps -e .

USER appuser

ENV BI_ANALYST_RUNTIME=/tmp/bi_analyst_runtime
# With a wildcard bind and no browser address, Streamlit looks up the host's public IP
# over the network at startup to print an "External URL". Naming the address prevents it.
ENV STREAMLIT_BROWSER_SERVER_ADDRESS=localhost

EXPOSE 8000 8501

CMD ["uvicorn", "bi_analyst.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
