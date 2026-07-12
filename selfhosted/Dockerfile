FROM python:3.12-slim

WORKDIR /app

# bcrypt is needed only for multi-user mode, but installing it always keeps the
# image identical whether or not multi-user mode is enabled at runtime.
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" bcrypt

COPY server.py index.html admin.html ./

# User data lives in a mounted volume so it survives rebuilds.
VOLUME ["/app/data"]
EXPOSE 8765

# Auth is OFF unless MULTIUSER=true at run time. Admin is a user role (no admin
# password); bootstrap a fresh store with INITIAL_ADMIN_USER/INITIAL_ADMIN_PASSWORD:
#   docker run ... -e MULTIUSER=true -e COOKIE_SECURE=true \
#     -e INITIAL_ADMIN_USER=you -e INITIAL_ADMIN_PASSWORD=... familycalc
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8765"]
