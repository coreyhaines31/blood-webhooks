# blood-webhooks

A small webhook relay written in [Blood](https://github.com/anomalyco/blood). It is one binary that receives webhooks over HTTP, keeps a copy of each one on local disk, and forwards it to one or more URLs you choose.

> [!WARNING]
> **Blood is early pre-alpha.** The language, standard library and packages change with no backward compatibility before 1.0. Blood's TLS and cryptography are unaudited, and this relay uses them for `https://` destinations. Treat this project as an experiment, not production infrastructure.

## What it does

- Listens for `POST` requests on any path, such as `/stripe` or `/github/push`.
- Stores each webhook in `webhooks.jsonl`: its ID, receive time, path, query, headers and body. Credential and signature headers are stored as `[redacted]`.
- Answers the sender `202 Accepted` as soon as the webhook is on disk.
- Forwards the webhook in the background to every destination set with `--to`, in order.
- Retries a failed forward 3 times, 500 ms apart (4 attempts in all), then records the outcome in `deliveries.jsonl`.
- Lists stored webhooks with their delivery results at `GET /webhooks`. When a token is set, that endpoint requires it.
- Prints one line for each webhook it receives and for each forward that succeeds or fails.

```
sender ──POST /stripe──▶ blood-webhooks ──▶ webhooks.jsonl
                              │ 202 Accepted
                              └─(queue)─▶ forward + retry ──▶ --to URL 1, URL 2, ...
                                                         └──▶ deliveries.jsonl
```

## Build

You need:

- Blood **0.0.24**. `package.blood` pins this version, and CI tests with it.
- Clang 16 or newer.
- Linux x86-64 (Haswell, Zen or newer) or arm64 with glibc 2.27+, or macOS 15+ on Apple Silicon. These are Blood's own platform limits.

Install Blood 0.0.24:

```sh
curl -fsSLO https://raw.githubusercontent.com/anomalyco/blood/v0.0.24/tools/install/install.sh
sh install.sh --version 0.0.24
export PATH="$HOME/.blood/bin:$PATH"
blood --version   # blood 0.0.24
```

Then build:

```sh
blood pkg fetch                       # fetches the http package, as locked in package.lock
blood build -o build/blood-webhooks
```

When a newer Blood is your default, the pin makes `blood` switch to 0.0.24 for this project. Without a terminal or in CI it does not download a missing pinned version on its own, so install 0.0.24 first or set `BLOOD_TOOLCHAIN_AUTO=1`. `BLOOD_TOOLCHAIN=X.Y.Z` overrides the pin.

## Run

```sh
RELAY_TOKEN=change-me ./build/blood-webhooks \
  --port 8787 \
  --to http://127.0.0.1:9000/hooks \
  --to https://hooks.example.com/incoming
```

| Flag | Default | Meaning |
|---|---|---|
| `--port N` | `8787` | Port to listen on |
| `--listen-all` | off | Listen on every IPv4 address. By default the relay accepts connections from this machine only |
| `--to URL` | none | Destination for every webhook. Repeat it for more. With none, webhooks are stored but not forwarded |
| `--data-dir DIR` | `relay-data` | Where `webhooks.jsonl` and `deliveries.jsonl` live. It is created if missing |
| `--token T` | none | Bearer token for `GET /webhooks`. Prefer the `RELAY_TOKEN` environment variable, since other users on the machine can see command-line flags |

Stop the relay with Ctrl-C or `SIGTERM`. It stops accepting requests, forwards anything still queued, and exits.

### Try it locally

`tests/fixtures/sink.py` is a small destination server (Python standard library only) that prints what it receives. Pass `--fail-first 2` to make it answer `500` twice before it succeeds, so you can watch the retries.

```sh
python3 tests/fixtures/sink.py --port 9000 --fail-first 2 &
RELAY_TOKEN=change-me ./build/blood-webhooks --to http://127.0.0.1:9000/in &

curl -i -X POST http://127.0.0.1:8787/stripe \
  -H 'Content-Type: application/json' \
  -d '{"type":"invoice.paid"}'
```

The relay prints:

```
received POST /stripe (23 bytes) as wh_1798317408968_1
forwarded wh_1798317408968_1 -> http://127.0.0.1:9000/in: ok 200 after 3 attempts
```

List what it stored, newest first. `limit` defaults to 50 and is capped at 500:

```sh
curl -H 'Authorization: Bearer change-me' 'http://127.0.0.1:8787/webhooks?limit=10'
```

```json
{"total":1,"webhooks":[{"webhook":{"id":"wh_1798317408968_1","received_at":"2026-12-26T20:36:48.968194836Z","path":"/stripe","query":"","headers":[{"name":"Content-Type","value":"application/json"}],"body":"{\"type\":\"invoice.paid\"}","body_encoding":"utf8","body_bytes":23},"deliveries":[{"webhook_id":"wh_1798317408968_1","destination":"http://127.0.0.1:9000/in","ok":true,"status":200,"attempts":3,"error":"","finished_at":"2026-12-26T20:36:49.972608271Z"}]}]}
```

`GET /healthz` answers `ok` for health checks.

## Details

**Answers to senders.** `202` with `{"id", "stored", "forwarding_to"}` once the webhook is stored. `500` if it could not be written to disk. `503` if it was stored but the forward queue (1,024 webhooks) is full. `413` for bodies over 1 MiB.

**Stored headers.** Every header is kept, in order. Values are replaced with `[redacted]` when the name is `Cookie`, `Set-Cookie`, `X-Api-Key`, `Api-Key` or `Apikey`, or contains `auth`, `token`, `secret`, `password`, `signature` or `session`, ignoring case. That covers `Authorization`, `Stripe-Signature`, `X-Hub-Signature-256` and `X-Gitlab-Token`.

**Stored bodies.** A UTF-8 body is stored as text. Any other body is stored as base64, with `"body_encoding": "base64"`.

**Forwarded requests.** Each destination gets a `POST` with the original body and headers, so signature checks still work at the destination. The relay drops connection-level headers (`Host`, `Content-Length`, `Connection`, `Transfer-Encoding` and similar) and adds `X-Webhook-Relay-Id` and `X-Webhook-Relay-Path`, the path the sender posted to. The destination URL is used exactly as given. The incoming path is not appended to it.

**Retries.** A connection error, a timeout (5 seconds per attempt), or a `408`, `425`, `429` or `5xx` answer is retried. Any other `4xx` is recorded as failed right away, since the destination is likely to give the same answer again.

## Tests

The tests use only local fixtures and servers on 127.0.0.1. Nothing reaches the public internet.

```sh
blood test                                   # unit tests: headers, store, retries, HTTP handling
blood build -o build/blood-webhooks
python3 tests/e2e.py build/blood-webhooks    # the real binary against local destination servers
```

The Blood tests use an in-memory file system, a test clock, and Blood's stub HTTP client. The end-to-end tests start the binary and three local destinations: one fails twice and then succeeds, one succeeds, and one always answers `503`. They check what was stored, what each destination received, the retry counts, the printed log, token protection, binary bodies, and a restart.

CI (`.github/workflows/ci.yml`) installs the pinned Blood, fetches packages, and runs the unit tests, `blood check`, `blood lint`, a build, and the end-to-end tests.

## Limits of v1

- **No replay.** The forward queue lives in memory. If the process is killed hard (crash, `kill -9`, power loss) before a webhook is forwarded, it stays on disk but is never sent. A webhook whose retries all fail is recorded as failed and not tried again. Senders' own retries are the only second chance.
- **One forwarding worker.** Webhooks and destinations are handled one at a time. A destination that times out on every attempt holds up the queue for about 20 seconds per webhook.
- **No verification of incoming webhooks.** Anyone who can reach the port can post. Keep the default loopback address, or put the relay behind a reverse proxy that checks the sender. The relay does not check signatures itself.
- **No TLS on the listener.** Terminate HTTPS in front of it. Outbound `https://` uses Blood's unaudited, pre-alpha TLS.
- **Credentials are forwarded.** `Authorization` and signature headers go to every destination unchanged, so configure only destinations you trust. Redaction applies only to the stored copy, and it matches on header names, not values.
- **Storage only grows.** There is no rotation or cleanup. `GET /webhooks` reads both files on each request, which is fine for thousands of webhooks, not millions.
- **Fixed settings.** 4 attempts, 500 ms apart, 5 s per attempt, 1 MiB bodies and a queue of 1,024 are constants in the source.
- **POST only.** `GET /webhooks` and `GET /healthz` are reserved, so a `POST` to `/webhooks` gets `405`.
- **One process per data directory.** Two relays sharing a directory may produce duplicate IDs.
- **No deduplication.** A webhook sent twice is stored and forwarded twice.

## Other Blood primitives

Other small open-source tools in the same set of Blood primitives:

- [blood-analytics](https://github.com/coreyhaines31/blood-analytics): a small self-hosted collector for pageviews and custom events
- [blood-seo-crawler](https://github.com/coreyhaines31/blood-seo-crawler): crawls a site and reports SEO problems
- [blood-forms](https://github.com/coreyhaines31/blood-forms): a single-binary endpoint that stores HTML form submissions
- [blood-links](https://github.com/coreyhaines31/blood-links): a short-link and UTM redirector with click reports
- [blood-email-verifier](https://github.com/coreyhaines31/blood-email-verifier): checks whether an email address can receive mail
- [blood-sitemap](https://github.com/coreyhaines31/blood-sitemap): checks sitemaps and robots.txt, and generates sitemaps
- [blood-structured-data](https://github.com/coreyhaines31/blood-structured-data): checks a page's JSON-LD structured data
- [blood-og-image](https://github.com/coreyhaines31/blood-og-image): writes 1200x630 Open Graph PNG images
- [blood-link-preview](https://github.com/coreyhaines31/blood-link-preview): reads a page's title, description, and Open Graph and Twitter tags
- [blood-uptime](https://github.com/coreyhaines31/blood-uptime): checks a site's status, response time, and TLS certificate expiry
- [blood-invoice](https://github.com/coreyhaines31/blood-invoice): renders an invoice PDF from JSON
- [blood-email-auth](https://github.com/coreyhaines31/blood-email-auth): checks a domain's SPF, DMARC, and DKIM records
- [blood-llms-txt](https://github.com/coreyhaines31/blood-llms-txt): checks that a site's llms.txt exists and has the usual shape

## License

MIT. See [LICENSE](LICENSE).
