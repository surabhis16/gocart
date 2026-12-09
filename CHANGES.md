# Changes in 0.7.1 (from 0.7.0)

The Kubernetes web gateway (two replicas) now has a `PodDisruptionBudget` (`minAvailable: 1`), so a node drain evicts its pods one at a time and never takes both down at once. The Payment service's parallel-charges test is no longer sensitive to a slow machine. See "Node maintenance on Kubernetes" in `docs/operations.md`. No service code changed.

**Verified.** `check-k8s.py` validates the budget with the other 27 objects (28 in all, schema-valid against Kubernetes 1.31, structure checks passing); the parallel-charges test passes 20 runs in a row under the race detector, and still fails if the charges are serialised.

# Changes in 0.7.0 (from 0.6.0)

Failure and recovery to run and show, a circuit breaker in the Order service, and HTTPS hosting on Azure.

## Fault tolerance and recovery

`make chaos` runs steady order traffic while the Product, Payment and Order services are killed one by one (Compose, Kubernetes pods, or your own commands), measures time to recover, and ends with ten checks that nothing was lost: one order per idempotency key, no stuck orders, one approved charge per confirmed order, no refused order charged, stock sold equals orders confirmed, read model agrees with what customers were told. `make backup` / `scripts/restore.sh` archive and restore every service volume with checksums; `make dr-drill` destroys all four volumes and restores, reporting RPO and RTO. **Circuit breaker** in the Order service for its Product and Payment calls (`BREAKER_THRESHOLD`, `BREAKER_COOLDOWN`; `gocart_circuit_state` and `gocart_circuit_trips` on `/metrics`, a **Circuit breakers** section in the Grafana dashboard, and a `CircuitOpen` alert). See "Failure and recovery" in `docs/operations.md`. Files: `order-service/internal/breaker/`, `scripts/chaos-demo.py`, `scripts/backup.sh`, `scripts/restore.sh`, `scripts/dr-drill.sh`, three `make` targets, `backups/` in `.gitignore`.

**Verified.** Against real running services, SIGKILLing Product, Payment and Order in turn: 243 orders, all ten checks pass; during the Product and Payment outages customers got `202` and every order finished by itself; during the Order outage requests were retried and none duplicated. Halving the Order event log mid-run makes the run report FAILED. The drill restored exactly the orders present at backup time (12 of 15; the 3 placed afterwards are the RPO), a corrupted archive is refused before anything is changed, and the scripts pass `bash -n`. The breaker: with Payment frozen, orders took 6.1 s each without it and returned in milliseconds once it opened; after Payment resumed the breaker closed and all 24 orders confirmed with nothing pending; declines never open it; against a real Prometheus the breaker queries return both dependencies, `CircuitOpen` fires while Payment hangs and clears when it answers, and the rules pass `promtool`; the Order service tests (breaker, both clients, race detector) pass.

## HTTPS hosting on Azure

`./scripts/azure-demo.sh up <name>` creates an Azure VM that serves GoCart at `https://<name>.<region>.cloudapp.azure.com`: Caddy gets a Let's Encrypt certificate, the VM pulls the published release images from ghcr.io, and only ports 22, 80 and 443 are open. Google and GitHub sign-in work there. `down` removes everything. Files: `docker-compose.https.yml`, `docker-compose.ghcr.yml`, `infra/caddy/Caddyfile`, `scripts/azure-demo.sh`, `PUBLIC_HOST` in `.env.example`, a CI check of the new compose files, and `bump-version.sh` now keeps the release images' version in step. See "Hosting on Azure over HTTPS" in `docs/operations.md`.

**Verified.** The merged compose files expose only 80 and 443; a real Caddy redirects http to https, routes `/dex/*` and `/` to different backends and sets HSTS; the start-up script is valid cloud-init; the script passes `shellcheck` and a dry run; a version bump up and back leaves every file identical.

# Changes in 0.6.0 (from 0.5.0)

An optional Prometheus and Grafana stack: `make observe`. Prometheus scrapes the five existing `/metrics` endpoints; Grafana opens on a provisioned **GoCart overview** dashboard (order pipeline, reconciler backlog, traffic, latency, 5xx, sign-ins). Five alert rules are in `infra/observability/rules.yml`. No service code changed.

Also documented: the **wishlist** added to the Cart service and the storefront (a heart on products, a Wishlist page, Move to Wishlist from the cart). `docs/architecture.md` has a "Wishlists" section, `docs/seed.md` a new job (J18) and its operations, and the smoke test checks it (123 checks in all, passing). Files: `docker-compose.observability.yml`, `infra/observability/`, a `make observe` target, a compose check in CI, and a section in `docs/operations.md`.

**Verified.** `smoke.sh` passes all 123 checks, wishlist included; 295 Go tests (354 with subtests) and 53 front-end tests pass. Every dashboard query returns data from a real Prometheus scraping the five running services; an induced Payment outage raises `gocart_orders_pending_work` and it drains to zero on recovery; `ServiceDown` fires 15 seconds into an outage and clears on recovery; the compose files merge cleanly (`docker compose config`); the rules pass `promtool`.

# Changes in 0.5.0 (from 0.4.0)

Adds real sign-in, a landing page, and an HTTPS edge. Customer identity is now verified, and every cart and order belongs to its owner.

## New
- **Sign-in with OpenID Connect**, handled by the web gateway (authorization code flow with PKCE; the ID token is checked for signature, issuer, audience, expiry and nonce). The session is a signed `HttpOnly` cookie, so no session store and any gateway replica can serve any request. Administrators are people whose verified email is on `ADMIN_EMAILS`; the admin key now lives only in the gateway.
- **Ownership is enforced in the services.** The gateway adds a short-lived signed identity (`X-Gocart-Identity`) to calls to the Order and Cart services; they refuse a customer acting in someone else's name (`403`) and show another customer's order as `404`. `REQUIRE_IDENTITY=true` (compose, Kubernetes) makes the customer routes fail closed. The OpenAPI files document the header, `401` and `403`.
- **Landing page** in the existing theme: a live price-list receipt, the real event history of an approved and a declined order, and the five services. The storefront browses publicly; cart, orders and the admin console need a sign-in. The admin-key box and the browser-stored customer id are gone.
- **Dex** (compose and Kubernetes) as the identity provider, configured from the environment: "Log in with Google" and "Log in with GitHub" switch on when their client IDs are set (`.env.example`, `docs/operations.md`), so there are no accounts or passwords in the repository's default config. Three throwaway demo accounts (password published) stay available behind `DEX_DEMO_USERS=true`, which compose and the demo overlays turn on. The Dex login pages are restyled in the GoCart theme (`infra/k8s/base/dex/theme`), and the browser-tab icon is now the price tag instead of the old indigo cart.
- **Kubernetes:** NetworkPolicies (default deny, then only real callers), HTTPS through Traefik with a cert-manager certificate and per-address rate limits (stricter on `/auth/`), as an opt-in `local-https` overlay (ingress-nginx was retired in March 2026), a self-signed issuer for local use and a Let's Encrypt example. `check-k8s.py` now also checks policies against who calls whom, that the routes, middlewares and certificate line up, and that the public address agrees across the gateway, Dex and the routes.
- `scripts/mint.py` makes the signed values for tests; `smoke.sh` has 99 checks (17 new: anonymous refusals, ownership between customers through the gateway and directly on the services, admin access, CSRF, spoofed headers).

## Compatibility
- **Breaking for direct callers.** With `REQUIRE_IDENTITY=true` the Order and Cart customer routes need the identity header, so a script calling them directly needs `scripts/mint.py`. Without the flag, services run as before for local use. The gateway refuses to start without `PUBLIC_URL`, an OIDC issuer and the secrets.
- New environment: `IDENTITY_SECRET` (32+ characters), `SESSION_SECRET`, `OIDC_*`, `PUBLIC_URL`, `ADMIN_EMAILS`. Compose and the overlays carry demo values.
- On Kubernetes the shop is opened through Traefik (overlay `local-https`) at `https://gocart.localtest.me:8443`; a plain port-forward to the gateway no longer completes sign-in.

## Numbers
279 Go tests (331 with subtests, all with `-race`), 25 front-end tests.

## Verified
- All Go and front-end tests, type-check, lint, build and generated API types.
- `check-k8s.py`: 27 objects schema-valid against Kubernetes 1.31, policies match callers, one public address across the gateway, Dex and the routes.
- `smoke.sh`: 99 of 99 checks on the running services.
- Sign-in and ownership in a real browser: two customers cannot see each other's cart or orders, the admin gate, sign-out.
- The full flow on Kubernetes through Traefik and Dex, with the demo accounts, Google and GitHub.
- Dex login pages in the GoCart theme, and the Dex config rendered for every combination of sign-in methods.

## Future scope
Server-side sessions for instant sign-out, and an external secrets manager. See the table in `docs/architecture.md`.

# Earlier: 0.4.0 (from 0.3.0)

Adds a web storefront and admin console, served by a fifth service. Nothing in the four existing services changed. If you committed 0.3.0 to git first, `git diff` after unzipping shows exactly this.

## New
- **`web-service/`** (port 3000): a Go gateway (standard library only) that embeds the compiled React app and forwards an allow-list of `/api/*` routes to the other four services. Stock reservations and charge creation are not forwarded. Errors keep their problem format; an unreachable service is a `502` naming it. `GET /api/status` reports each service's health. A test ties every forwarded route to the OpenAPI files.
- **`web-service/frontend/`**: React 19, TypeScript, Vite, Tailwind, React Router, TanStack Query. Shop, cart with a test-payment-method picker (declined, no funds, expired, flaky, slow and down cards), orders, an order page set out as a receipt that updates itself while the order settles, cancel, and an admin console behind the admin key (orders with ship, deliver and cancel; an order inspector with the charge and the full event log; products and stock; service health). API types are generated from `docs/openapi/`. A guide for whoever restyles it is in `frontend/DESIGN.md`.
- Multi-stage `Dockerfile` (Node builds the app, Go embeds it, `scratch` runs it), compose (port 3000), a Kubernetes manifest with two replicas and a rolling update, a Terraform repository and log group, a `frontend` CI job (type-check, lint, tests, build, generated types up to date), release matrix, `ship.sh`, `cleanup.sh`, `bump-version.sh`, `check-k8s.py`, and `make web` / `make web-dev`.
- `smoke.sh` has 82 checks: ten new ones cover the gateway (app served, deep links, security header, internal routes refused, a cart read through it).

## Compatibility
- Everything is additive. Ports 8080 to 8083 and every endpoint are unchanged.
- Terraform gains one repository and one log group (the plan grows by the resources for the fifth service).

## Numbers
227 Go tests (276 with subtests, all with `-race`) and 20 front-end tests.

## Verified
All Go tests, the front-end tests, type-check, lint and production build; the five real processes driven in a real browser; `check-k8s.py`; the five images build and start under Compose; `smoke.sh` passes 82 of 82; `terraform validate` passes and the plan adds 16 resources; the Cassandra job and the full CI run are green; the Cassandra staging flow runs on Kubernetes. The README verification table lists each part.