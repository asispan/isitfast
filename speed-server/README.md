# India speed server - `speed-in.isitfast.cloud`

The website's speed-test endpoint. It runs in India, on a Google Cloud VM in Mumbai (`asia-south1-a`). It works exactly like the Cloudflare Worker in `../speed-worker` (`/__down`, `/__up`, the same signed byte receipts and the same `RECEIPT_KEY`), so the origin checks results from both in the same way.

**Why it exists:** our Worker runs on a Cloudflare free-plan zone, and several Indian ISPs send free-plan traffic to Cloudflare in Singapore or Marseille instead of India. Measured in our own test data, Hathway users always landed in SIN or MRS (52–160 ms) and read 55–198 Mbps down / 4–31 Mbps up on a line that measures 221/214 Mbps on Speedtest.net. Airtel and Jio also often land abroad. `web/speedtest.js` therefore always tests against this server. If it can't be reached, the page uses the backup below, then our Worker and then `speed.cloudflare.com`, but only when the visitor's connection reaches them at a Cloudflare location in India; otherwise the test stops with an error.

| Part | What |
|---|---|
| VM | `speed-in-1`, e2-medium (2 shared vCPU, 4 GB), Debian 12, Premium network tier, project `is-it-fast-asis` |
| IP | static `34.93.251.178` (`speed-in`), DNS-only A record (not proxied - proxying would route it back through Cloudflare) |
| TLS | Caddy, automatic Let's Encrypt, HTTP/1.1 + HTTP/2 → `127.0.0.1:8080` |
| App | `server.mjs`, Node 18, no dependencies, systemd `isitfast-speed` |
| Secret | `/etc/isitfast-speed.env` (`RECEIPT_KEY=…`, mode 600), copied from the origin; never committed |
| Kernel | BBR; send buffer capped at 8 MB so download receipts can't run far ahead of delivery (`startup.sh`) |

## Deploy an update

```bash
gcloud compute scp server.mjs Caddyfile isitfast-speed.service speed-in-1:/tmp/ --zone=asia-south1-a
gcloud compute ssh speed-in-1 --zone=asia-south1-a --command='sudo install -m644 /tmp/server.mjs /opt/isitfast-speed/ && sudo install -m644 /tmp/Caddyfile /etc/caddy/Caddyfile && sudo systemctl restart isitfast-speed && sudo systemctl reload caddy'
curl -s https://speed-in.isitfast.cloud/cdn-cgi/trace   # colo=GCPBOM
```

## Cost

The money goes on outgoing data (each test's download), not the VM. A full WiFi test downloads up to 400 MB, and a mobile one up to 75 MB. It's paid from the Google Cloud free-trial credit, which **ends on 17 Feb 2027**. After that the VM stops unless the billing account is upgraded, and all website tests move to the backup, which is slower and limited. The Android apps have no backup and will fail. Upgrade billing or move the main server before then.


## Backup - `speed-in2.isitfast.cloud`

The same `server.mjs` in a container on a shared Hostinger VPS in Mumbai (`compose.backup.yml`, `colo=HSTBOM`), behind the VPS's reverse proxy. The page uses it only when the main server can't be reached.

- **Limited on purpose:** 1.5 CPUs, 256 MB, and `MAX_STREAMS=12`. Once 12 transfers are running it answers new tests with 503, and the page moves on to the next server. If a transfer is refused partway, the page discards that test and restarts it on the next server. No transfer may last more than 30 s, so stalled connections can't hold the slots. Refused uploads are read (up to 4 MB, 12 at once) so the browser sees the 503; anything beyond that is cut off.
- **Slower than the main server:** measured 387 Mbps down and 586 Mbps up from the main server (4 streams, 24 Dec 2026), so very fast lines read low.
- **Proxy settings that matter:** HTTP/1.1 only, request and response buffering off, gzip off, DNS-only record.
