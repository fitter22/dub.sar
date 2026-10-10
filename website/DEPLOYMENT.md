# Deploying the website

The website build produces a static directory at `website/dist/`. The output is deployment-neutral: it requires no server-side application logic, database, or Worker. Any static web server can serve it.

Tablet execution happens entirely client-side in the visitor's browser through WebAssembly and Pyodide 314.0.7. The web server only serves static files (`index.html`, CSS, JavaScript, catalog metadata, the DUB.SAR wheel, and runner script).

The documentation site stays hosted on GitHub Pages at <https://fitter22.github.io/dub.sar/>, published separately by `.github/workflows/deploy-docs.yml`. Do not mix documentation site deployment with playground hosting.

## Build output

Build locally or in CI:

```bash
cd website
npm ci
npm run build
npm test
```

The output in `website/dist/` contains:
- `index.html`: The landing page and playground UI.
- `assets/`: Bundled TypeScript application code and styles with relative URLs (`base: "./"`).
- `catalog.json`: Pre-parsed examples and metadata from `examples/*.dub`.
- `runtime/`:
  - `dubsar-<version>-py3-none-any.whl`: The repository wheel for in-browser execution.
  - `runner.py`: The Pyodide bridge script that invokes DUB.SAR.
  - `manifest.json`: Version and file index for the client runtime.
  - `sample.wat` and `sample.wasm`: Sample WebAssembly module output from the native WAT backend (when `wat2wasm` is installed).

Because all asset links and runtime requests are relative to `document.baseURI`, the site can be deployed at the domain root (`https://example.com/`) or under an arbitrary subpath (`https://example.com/dub-sar/`).

## Recommended deployment: Self-hosted ROCK Pi S0 with Cloudflare Tunnel

For production hosting, the recommended architecture pairs a self-hosted static file origin (such as a ROCK Pi S0 single-board computer) with Cloudflare Tunnel for public ingress:

```
  visitor
     ↓ HTTPS
  Cloudflare Edge (DNS, TLS, CDN, DDoS protection)
     ↓ Cloudflare Tunnel (outbound-only encrypted connection)
  cloudflared daemon on ROCK Pi S0
     ↓ localhost:8080 (or Unix domain socket)
  Caddy or Nginx serving website/dist
```

### Why Cloudflare Tunnel?

1. **No static IPv4 required**: The ROCK Pi S0 can operate behind a standard residential ISP or dynamic IP connection.
2. **No inbound ports or port forwarding**: `cloudflared` initiates an outbound-only connection to Cloudflare's edge network. No router ports (80/443) or NAT rules are opened into the home network.
3. **Edge SSL/TLS termination**: Cloudflare manages public SSL certificates and provides edge caching for static assets.
4. **Lightweight origin load**: The ROCK Pi S0 only serves static files. All tablet execution runs on the client's device, so the S0 requires minimal CPU and RAM.

### Origin web server configuration

Install Caddy or Nginx on the ROCK Pi S0 to serve `/var/www/dub-sar` (the contents of `website/dist`):

#### Option A: Caddy (recommended for simplicity)

`/etc/caddy/Caddyfile`:
```caddyfile
:8080 {
    root * /var/www/dub-sar
    file_server
    encode gzip zstd

    header {
        X-Content-Type-Options nosniff
        X-Frame-Options DENY
        Referrer-Policy strict-origin-when-cross-origin
    }
}
```

#### Option B: Nginx

`/etc/nginx/sites-available/dub-sar`:
```nginx
server {
    listen 127.0.0.1:8080;
    server_name _;
    root /var/www/dub-sar;
    index index.html;

    location / {
        try_files $uri $uri/ /index.html;
    }

    gzip on;
    gzip_types text/plain text/css application/json application/javascript application/wasm image/svg+xml;
}
```

### Cloudflare Tunnel setup on the ROCK Pi S0

1. Install `cloudflared` on the ROCK Pi S0 following the official guide: <https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/>
2. Authenticate and create a named tunnel:
   ```bash
   cloudflared tunnel login
   cloudflared tunnel create dub-sar
   ```
3. Configure the tunnel in `/etc/cloudflared/config.yml`:
   ```yaml
   tunnel: <TUNNEL_ID>
   credentials-file: /etc/cloudflared/<TUNNEL_ID>.json

   ingress:
     - hostname: dubsar.example.org
       service: http://localhost:8080
     - service: http_status:404
   ```
4. Route the hostname to the tunnel:
   ```bash
   cloudflared tunnel route dns dub-sar dubsar.example.org
   ```
5. Enable and start the systemd service:
   ```bash
   sudo cloudflared service install
   sudo systemctl enable --now cloudflared
   ```

### Pull-based deployment workflow

To avoid exposing SSH ports or storing credentials for the home network in GitHub Actions, deployment from CI should follow a pull-based model:

1. **GitHub Actions build**: On push to `main`, `.github/workflows/website.yml` builds and tests `website/dist`, creating a release tarball or workflow artifact (`dub-sar-dist.tar.gz`).
2. **Pull script on ROCK Pi S0**: A cron job or systemd timer runs a lightweight update script:
   ```bash
   #!/usr/bin/env bash
   set -euo pipefail
   TARGET_DIR="/var/www/dub-sar"
   TMP_DIR="/tmp/dub-sar-deploy"

   # Download latest release asset from GitHub releases or artifact store
   mkdir -p "$TMP_DIR"
   curl -sL https://github.com/fitter22/dub.sar/releases/download/latest/dub-sar-dist.tar.gz -o "$TMP_DIR/dist.tar.gz"

   # Extract and atomically replace the served directory
   tar -xzf "$TMP_DIR/dist.tar.gz" -C "$TMP_DIR"
   rsync -a --delete "$TMP_DIR/dist/" "$TARGET_DIR/"
   rm -rf "$TMP_DIR"
   ```

## Alternative: Cloudflare Pages

If self-hosting is deferred or a secondary preview mirror is desired, `website/dist` can optionally be uploaded to Cloudflare Pages:

```bash
npx wrangler pages deploy website/dist --project-name=dub-sar
```

Pages is entirely optional and does not dictate the site architecture.

## Release gate and browser verification checklist

Before tagging a release or deploying the built site to public ingress, verify these release gates:

- [ ] **Automated CI checks**: `npm test` passes in `website/` (verifying catalog integrity, Pyodide 314.0.7 loading, package wheel installation, interpreter and VM execution, and diagnostics).
- [ ] **First-load runtime boot**: In an incognito browser window, navigate to the playground. Confirm the status message transitions from "Loading the WebAssembly runtime..." to "Runtime ready. This tablet runs in your browser." and displays the DUB.SAR version string.
- [ ] **Scholar mode execution**: Select "Scholar 3-4-5 Triangle" (`first_tablet_scholar.dub`). Click "Inscribe". Confirm the output shows `5 meter`.
- [ ] **Tablet mode execution**: Select "Tablet 3-4-5 Triangle" (`first_tablet.dub`). Click "Inscribe". Confirm the output shows `5 meter`.
- [ ] **Diagnostic positioning**: Introduce an error into the editor (e.g. `x : 1 meter + 1 day`). Click "Inscribe". Confirm the diagnostic box renders the formatted error, and the cursor jumps to the invalid location.
- [ ] **Time limit enforcement**: Inscribe a tablet with a long loop (e.g. `consider n from 1 through 1000000`). Confirm execution terminates within 8 seconds with the message "Stopped at the time limit. Runtime reset", and clicking "Inscribe" on a small tablet immediately reboots and runs.
- [ ] **Runtime failure retry**: If network connectivity fails during initial runtime download, confirm clicking "Inscribe" retries loading rather than leaving the playground permanently wedged.
- [ ] **Stale-result race**: Start running a computation and immediately select another example. Confirm the incoming result is discarded and does not overwrite the newly selected source.
