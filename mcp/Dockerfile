FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mcp_server.py .

# /data holds the sign-ins (see docker-compose.yml). A new volume mounted there
# takes over this folder's owner, so the server can write to it.
RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin app && install -d -o app -g app /data
USER app

CMD ["python3", "mcp_server.py"]
