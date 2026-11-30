# 1. Base OS (Debian 12 Bookworm for Playwright + Chrome compatibility)
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99

# 2. Install Xvfb, xauth & netcat
RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb xauth \
    libgcc-s1 \
    wget \
    gnupg \
    ca-certificates \
    netcat-traditional \
    && rm -rf /var/lib/apt/lists/*

# 3. Install Official Google Chrome Stable
RUN wget -q -O - https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg \
    && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends google-chrome-stable \
    && rm -rf /var/lib/apt/lists/*

# 4. Install Python dependencies
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install chromium --with-deps

# 5. Copy Shared Core (common/), All 6 OTA Folders, and master_worker.py
COPY common/ ./common/
COPY goibibo/ ./goibibo/
COPY easemytrip/ ./easemytrip/
COPY ixigo/ ./ixigo/
COPY cleartrip/ ./cleartrip/
COPY yatra/ ./yatra/
COPY mmt/ ./mmt/
COPY master_worker.py .

# 6. Bake SHA-256 fingerprints of all original scraper scripts at image build time
RUN python3 -c 'import hashlib, json; files = ["goibibo/goibibo.py", "easemytrip/easemytrip.py", "ixigo/ixigo.py", "cleartrip/cleartrip.py", "yatra/yatra.py", "mmt/mmt_v3/mmt.py"]; hashes = {f: hashlib.sha256(open(f, "rb").read()).hexdigest() for f in files}; json.dump(hashes, open("/app/baked_hashes.json", "w"), indent=2); print("[+] Baked SHA256 hashes:", hashes)'

# 7. Wait for Tailscale SOCKS5 proxy on 127.0.0.1:1055, then launch master_worker.py inside Xvfb
CMD ["sh", "-c", "echo '[*] Waiting for Tailscale SOCKS5 proxy on 127.0.0.1:1055...' && while ! nc -z 127.0.0.1 1055; do sleep 1; done && echo '[+] Proxy port 1055 is live! Launching master_worker.py...' && xvfb-run -a --server-args='-screen 0 1920x1080x24' python3 -u /app/master_worker.py"]
