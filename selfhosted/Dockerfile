FROM python:3.12-slim

WORKDIR /app

# bcrypt is needed only for multi-user mode, but installing it always keeps the
# image identical whether or not ADMIN_PASSWORD is set at runtime.
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" bcrypt

COPY server.py index.html admin.html ./

# User data lives in a mounted volume so it survives rebuilds.
VOLUME ["/app/data"]
EXPOSE 8765

# Auth is OFF unless ADMIN_PASSWORD is set at run time:
#   docker run ... -e ADMIN_PASSWORD=... -e COOKIE_SECURE=true familycalc
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8765"]
