# One image for all signal services; the command picks which one runs:
#   python -m signalkit.producer | signalkit.processor | signalkit.bootstrap
# Red Hat UBI 9 + Python 3.12, pinned to an exact build so every image is identical.
FROM registry.access.redhat.com/ubi9/python-312:9.9-1797267368

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Dependencies first (cached between builds). --require-hashes rejects any tampered package.
COPY requirements.txt ./
RUN pip install --require-hashes --no-deps -r requirements.txt

# The code, owned by root and read-only for the user the service runs as
USER 0
COPY signalkit/ ./signalkit/
RUN python -m compileall -q signalkit && chmod -R a-w,go+rX signalkit

# Non-root. OpenShift replaces this with a random UID anyway; group 0 can still read the code.
USER 1001
CMD ["python", "-m", "signalkit.processor"]
