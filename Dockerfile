# CTMC paper runner, packaged for an always-on Linux host (Azure VM).
# Paper only: this release refuses --live in code, and no wallet key goes in here.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Run as a plain user, not root. The uid is fixed so the host's data folder can be chowned to it.
RUN useradd --create-home --uid 10001 ctmc
WORKDIR /app

# Dependencies first, so code changes don't reinstall them on every build.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY ctmc ./ctmc
COPY config.yaml celebrities.yaml ./
RUN mkdir -p data && chown ctmc:ctmc data

# The commit this image was built from, shown in the desk report's health section.
ARG GIT_SHA=unknown
ENV CTMC_VERSION=$GIT_SHA \
    MPLBACKEND=Agg \
    MPLCONFIGDIR=/tmp/matplotlib

USER ctmc
# Everything the bot remembers (paper cash, positions, journal, check-in log) lives here.
VOLUME ["/app/data"]

# The bot treats Ctrl+C (SIGINT) as a clean stop.
STOPSIGNAL SIGINT
CMD ["python", "-m", "ctmc", "run", "--market-only"]
