FROM mcr.microsoft.com/playwright/python:v1.66.0-noble@sha256:3bf4f79ee1a783259b966e0b6f5ec2275c50090afdcb08b12bb4cc03d53396d0
RUN python3 -m pip install --no-cache-dir uv==0.10.12
WORKDIR /opt/skill
COPY pyproject.toml uv.lock .python-version ./
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_PROJECT_ENVIRONMENT=/opt/skill/.venv
RUN uv sync --frozen --python 3.12.12 && chmod -R a+rX /opt/python /opt/skill
COPY scripts scripts
COPY tests tests
COPY fixtures fixtures
COPY assets assets
COPY runtime/entry.py runtime/entry.py
ENV PYTHONPATH=/opt/skill/scripts HOME=/tmp/shortlist-home
USER pwuser
ENTRYPOINT ["/opt/skill/.venv/bin/python", "/opt/skill/runtime/entry.py"]
CMD ["test"]
