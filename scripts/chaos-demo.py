#!/usr/bin/env python3
"""Fault-tolerance demo: keep customers ordering, kill services under them, and prove nothing was lost.

    ./scripts/chaos-demo.py                         # docker compose (the default)
    ./scripts/chaos-demo.py --mode k8s -n gocart-staging
    ./scripts/chaos-demo.py --victims order-service --down 15

While a steady stream of customers places orders (each retrying the same
Idempotency-Key when it gets no answer, as a real client would), it kills the
Product, Payment and Order services one after another with SIGKILL, brings
each back, and lets the system settle. Then it checks, from the outside, the
things that must stay true however badly the run went:

  1. every order the customer was told about exists exactly once
  2. no order is stuck half-way: each is confirmed, or cleanly refused
  3. every confirmed order has exactly one approved charge, and no
     refused order has one
  4. stock sold equals stock taken: nothing oversold, nothing leaked
  5. the Order service's read model, rebuilt after its crash, agrees

It exits non-zero if any of them fails. It creates its own product, so the
demo catalogue is untouched, and it can be run repeatedly.

Backends (how a service is killed and brought back):
  compose  `docker compose kill <svc>`, then Docker's restart policy or `docker compose start`
  k8s      `kubectl delete pod --force`; the Deployment recreates it (no manual step)
  cmd      your own commands:  --kill-cmd 'pkill -9 -f {svc}' --start-cmd './run.sh {svc}'

Needs the services reachable on PRODUCT, ORDER and PAYMENT (defaults
localhost:8080-8082), the ADMIN_KEY, and IDENTITY_SECRET (set it empty when the
services run without one). In k8s mode, port-forward the three services first.
"""
import argparse, base64, collections, hashlib, hmac, json, os, re, subprocess, sys, threading, time, urllib.error, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor

PRODUCT = os.environ.get("PRODUCT", "http://localhost:8080")
ORDER = os.environ.get("ORDER", "http://localhost:8081")
PAYMENT = os.environ.get("PAYMENT", "http://localhost:8082")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "dev-admin-key")
IDENTITY_SECRET = os.environ.get("IDENTITY_SECRET", "dev-identity-secret-change-me-0123456789")
URL = {"product-service": PRODUCT, "order-service": ORDER, "payment-service": PAYMENT}
TERMINAL = {"confirmed", "rejected", "payment_failed", "expired", "cancelled", "shipped", "delivered"}

ap = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter, epilog="\n".join(__doc__.split("\n")[2:]))
ap.add_argument("--mode", choices=["compose", "k8s", "cmd"], default="compose")
ap.add_argument("--victims", default="product-service,payment-service,order-service", help="comma-separated, killed in this order")
ap.add_argument("--down", type=float, default=8, help="seconds a victim is left down (compose and cmd modes)")
ap.add_argument("--between", type=float, default=6, help="seconds of healthy traffic between kills")
ap.add_argument("--warmup", type=float, default=4)
ap.add_argument("--workers", type=int, default=4, help="customers ordering at the same time")
ap.add_argument("--orders-per-worker", type=int, default=2000, help="upper limit per customer; traffic normally runs until the last recovery")
ap.add_argument("--settle", type=float, default=90, help="seconds allowed for the system to finish everything after the last recovery")
ap.add_argument("--compose", default=os.environ.get("COMPOSE", "docker compose"), help="the compose command, e.g. 'docker compose -f a.yml -f b.yml'")
ap.add_argument("-n", "--namespace", default="gocart-staging")
ap.add_argument("--kill-cmd", help="cmd mode: command template that kills {svc}")
ap.add_argument("--start-cmd", help="cmd mode: command template that starts {svc}")
args = ap.parse_args()

run = uuid.uuid4().hex[:8]
t_start = time.time()
BOLD, GREEN, RED, DIM, END = "\033[1m", "\033[32m", "\033[31m", "\033[2m", "\033[0m"
if not sys.stdout.isatty():
    BOLD = GREEN = RED = DIM = END = ""


def now():
    return "%5.1fs" % (time.time() - t_start)


def say(msg):
    print("\n%s%s%s" % (BOLD, msg, END), flush=True)


def log(msg):
    print("  %s  %s" % (now(), msg), flush=True)


def call(method, url, body=None, headers=None, timeout=8):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, OSError, TimeoutError, ConnectionError):
        return None, None  # no answer at all: the service is down or the connection broke


def identity(cust):
    """The signed header the gateway adds for a signed-in customer (see scripts/mint.py)."""
    if not IDENTITY_SECRET:
        return {}
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    body = "v1." + b64(json.dumps({"sub": cust, "exp": int(time.time()) + 600}, separators=(",", ":")).encode())
    return {"X-Gocart-Identity": body + "." + b64(hmac.new(IDENTITY_SECRET.encode(), body.encode(), hashlib.sha256).digest())}


ADMIN = {"Authorization": "Bearer " + ADMIN_KEY}


def metric_sum(base, name, label=None):
    """Sum of a gauge from /metrics (optionally only series with label=value); None if unreachable."""
    try:
        text = urllib.request.urlopen(base + "/metrics", timeout=5).read().decode()
    except (urllib.error.URLError, OSError, TimeoutError):
        return None
    total = 0.0
    for line in text.splitlines():
        if not line.startswith(name):
            continue
        m = re.match(r"^%s(\{[^}]*\})?\s+([0-9.eE+-]+)$" % re.escape(name), line)
        if not m or (label and label not in (m.group(1) or "")):
            continue
        total += float(m.group(2))
    return total


def healthy(svc):
    try:
        return urllib.request.urlopen(URL[svc] + "/healthz", timeout=2).status == 200
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)


# ---------------------------------------------------------------- how to kill and restore a service
def kill(svc):
    if args.mode == "compose":
        r = sh("%s kill %s" % (args.compose, svc))
    elif args.mode == "k8s":
        r = sh("kubectl -n %s delete pod -l app.kubernetes.io/name=%s --grace-period=0 --force" % (args.namespace, svc))
    else:
        r = sh(args.kill_cmd.format(svc=svc))
    if r.returncode != 0:
        sys.exit("could not kill %s: %s" % (svc, (r.stderr or r.stdout).strip()))


def bring_back(svc):
    """Returns a short note on who restarted it."""
    if args.mode == "k8s":
        sh("kubectl -n %s wait --for=condition=Ready pod -l app.kubernetes.io/name=%s --timeout=180s" % (args.namespace, svc))
        return "recreated by its Deployment"
    if args.mode == "compose":
        running = sh("%s ps --status running --services" % args.compose).stdout.split()
        if svc in running:
            return "restarted by Docker's restart policy"
        sh("%s start %s" % (args.compose, svc))
        return "started again by the script"
    sh(args.start_cmd.format(svc=svc))
    return "started by --start-cmd"


# ---------------------------------------------------------------- traffic
lock = threading.Lock()
stop = threading.Event()
phase = ["warm-up"]
attempts = collections.defaultdict(collections.Counter)   # phase -> outcome -> count (every request)
orders = {}      # idempotency key -> {"cust", "id", "code", "answered_in", ...}
unexpected = []


def classify(code, resp):
    if code is None:
        return "no answer"
    if code in (200, 201):
        return "%d confirmed" % code
    if code == 202:
        return "202 accepted (finishing later)"
    if code == 402:
        return "402 declined"
    if code == 409:
        return "409 refused"
    if code in (502, 503, 504):
        return "%d unavailable" % code
    return "%s UNEXPECTED" % code


def worker(w, product_id):
    cust = "cust_chaos_%s_%d" % (run, w)
    for i in range(args.orders_per_worker):
        if stop.is_set():
            return
        key = "chaos-%s-%d-%d" % (run, w, i)
        body = {"customer_id": cust, "payment_token": "tok_visa", "items": [{"product_id": product_id, "quantity": 1}]}
        first = time.time()
        tries = 0
        while True:
            ph = phase[0]
            code, resp = call("POST", ORDER + "/orders", body, {"Idempotency-Key": key, **identity(cust)})
            tries += 1
            with lock:
                attempts[ph][classify(code, resp)] += 1
                if code is not None and code not in (200, 201, 202, 402, 409, 502, 503, 504):
                    unexpected.append((key, code, resp))
            if code in (200, 201, 202, 402, 409):
                oid = (resp or {}).get("id") or (resp or {}).get("order_id")
                with lock:
                    orders[key] = {"cust": cust, "id": oid, "code": code, "tries": tries, "took": time.time() - first, "body": body}
                break
            if time.time() - first > 120:   # a client would give up eventually
                with lock:
                    orders[key] = {"cust": cust, "id": None, "code": code, "tries": tries, "took": time.time() - first, "body": body}
                break
            time.sleep(0.5)   # no answer or "unavailable": the same request again, the same key
        time.sleep(0.3)


# ---------------------------------------------------------------- run
if args.mode == "cmd" and not (args.kill_cmd and args.start_cmd):
    sys.exit("--mode cmd needs --kill-cmd and --start-cmd")
victims = [v.strip() for v in args.victims.split(",") if v.strip()]
for v in victims:
    if v not in URL:
        sys.exit("can only kill product-service, payment-service or order-service (got %s)" % v)
for svc in URL:
    if not healthy(svc):
        sys.exit("%s is not healthy at %s; start the stack first" % (svc, URL[svc]))

say("Fault-tolerance demo: %d customers ordering while %s are killed" % (args.workers, ", ".join(victims)))
STOCK = args.workers * args.orders_per_worker + 20
code, prd = call("POST", PRODUCT + "/products", {"name": "Chaos widget " + run, "price_minor": 10000, "stock": STOCK}, ADMIN)
if code != 201:
    sys.exit("could not create the demo product (status %s); is ADMIN_KEY right?" % code)
pid = prd["id"]
base_approved = metric_sum(PAYMENT, "gocart_charges", 'status="approved"') or 0
base_orders = metric_sum(ORDER, "gocart_orders") or 0
log("product %s with %d in stock; every order takes 1" % (pid, STOCK))

threads = [threading.Thread(target=worker, args=(w, pid), daemon=True) for w in range(args.workers)]
for t in threads:
    t.start()
log("traffic started")
time.sleep(args.warmup)

timeline = []
for v in victims:
    phase[0] = "%s down" % v
    t_kill = time.time()
    kill(v)
    log("%sKILLED%s %s (SIGKILL: no clean shutdown)" % (RED, END, v))
    if args.mode != "k8s":
        time.sleep(args.down)
    who = bring_back(v)
    log("%s%s%s" % (GREEN, who, END) + " " + v)
    t_back = time.time()
    for _ in range(300):
        if healthy(v):
            break
        time.sleep(0.2)
    t_healthy = time.time()
    log("%s answers /healthz again (%.1fs after the kill)" % (v, t_healthy - t_kill))
    timeline.append((v, t_kill - t_start, t_healthy - t_kill, who))
    phase[0] = "after %s" % v
    time.sleep(args.between)

phase[0] = "settling"
log("stopping new orders; waiting for in-flight ones and the reconciler")
stop.set()
for t in threads:
    t.join(timeout=150)

order_ids = {o["id"] for o in orders.values() if o["id"]}


def fetch(item):
    key, o = item
    if not o["id"]:
        return key, None
    code, resp = call("GET", "%s/orders/%s" % (ORDER, o["id"]), headers=identity(o["cust"]))
    return key, (resp or {}).get("status") if code == 200 else None


deadline = time.time() + args.settle
stuck = {}
while True:
    pending = metric_sum(ORDER, "gocart_orders_pending_work")
    with ThreadPoolExecutor(16) as ex:
        status = dict(ex.map(fetch, list(orders.items())))
    stuck = {k: s for k, s in status.items() if s not in TERMINAL}
    if pending == 0 and not stuck:
        break
    if time.time() > deadline:
        break
    time.sleep(2)
log("settled after %.1fs" % (time.time() - (deadline - args.settle)) if not stuck else "gave up waiting (%d orders not finished)" % len(stuck))

# ---------------------------------------------------------------- what the customers saw
say("What customers experienced")
phases = list(attempts)
width = max(len(p) for p in phases) + 2
outcomes = sorted({o for c in attempts.values() for o in c})
print("  %-*s %s" % (width, "phase", "  ".join("%s" % o for o in outcomes)))
for p in phases:
    print("  %-*s %s" % (width, p, "  ".join(str(attempts[p].get(o, 0)).rjust(len(o)) for o in outcomes)))
slow = max((o["took"] for o in orders.values()), default=0)
retried = sum(1 for o in orders.values() if o["tries"] > 1)
print("\n  %d orders placed; %d needed the same request repeated (no answer or unavailable); slowest took %.1fs from first try to answer" % (len(orders), retried, slow))

say("Recovery")
for v, at, took, who in timeline:
    print("  %-16s killed at %5.1fs, healthy again after %4.1fs  (%s)" % (v, at, took, who))

# ---------------------------------------------------------------- the checks
say("Checks, made from the outside after the run")
problems = []


def check(ok, msg, detail=""):
    print("  %s%s%s  %s%s" % (GREEN if ok else RED, "ok  " if ok else "FAIL", END, msg, ("  " + DIM + detail + END) if detail else ""))
    if not ok:
        problems.append(msg + (": " + detail if detail else ""))


# 1. one order per key: replay every key, the same body, and compare
def replay(item):
    key, o = item
    code, resp = call("POST", ORDER + "/orders", o["body"], {"Idempotency-Key": key, **identity(o["cust"])})
    return key, (resp or {}).get("id") or (resp or {}).get("order_id")


with ThreadPoolExecutor(16) as ex:
    replayed = dict(ex.map(replay, list(orders.items())))
unanswered = [k for k, o in orders.items() if not o["id"]]
changed = [k for k, o in orders.items() if o["id"] and replayed.get(k) != o["id"]]
for k in unanswered:   # the customer never got an answer: the replay is what settles it
    if replayed.get(k):
        orders[k]["id"] = replayed[k]
        order_ids.add(replayed[k])
missing = [k for k in orders if not replayed.get(k)]
check(not changed and not missing, "every key maps to exactly one order",
      "%d keys; repeating each request returned the same order every time" % len(orders) if not changed and not missing
      else "%d changed, %d missing" % (len(changed), len(missing)))

per_cust = collections.defaultdict(set)
for k, o in orders.items():
    per_cust[o["cust"]].add(replayed.get(k))
listed_ok = True
for cust, ids in per_cust.items():
    code, resp = call("GET", "%s/orders?customer_id=%s&limit=200" % (ORDER, cust), headers=identity(cust))
    listed = {i["id"] for i in (resp or {}).get("items", [])}
    if code != 200 or listed != ids:
        listed_ok = False
check(listed_ok, "no customer has an order they did not place, or one missing from their list", "%d customers" % len(per_cust))

# 2. nothing stuck half-way
with ThreadPoolExecutor(16) as ex:
    status = dict(ex.map(fetch, list(orders.items())))
by_status = collections.Counter(status.values())
stuck = [k for k, s in status.items() if s not in TERMINAL]
check(not stuck, "no order is stuck half-way", ", ".join("%d %s" % (n, s) for s, n in sorted(by_status.items(), key=lambda x: -x[1])))
pending = metric_sum(ORDER, "gocart_orders_pending_work")
check(pending == 0, "the reconciler has nothing left to do", "pending work: %s" % pending)

# 3. money
confirmed = [orders[k]["id"] for k, s in status.items() if s == "confirmed"]
not_paid = [orders[k]["id"] for k, s in status.items() if s in ("rejected", "payment_failed", "expired", "cancelled")]


def charge(oid):
    code, resp = call("GET", "%s/charges/%s" % (PAYMENT, oid), headers=ADMIN)
    return code, (resp or {}).get("status")


with ThreadPoolExecutor(16) as ex:
    paid = list(ex.map(charge, confirmed))
    unpaid = list(ex.map(charge, not_paid))
bad_paid = [c for c in paid if c != (200, "approved")]
bad_unpaid = [c for c in unpaid if c[1] == "approved"]
check(not bad_paid, "every confirmed order has an approved charge", "%d confirmed orders" % len(confirmed))
check(not bad_unpaid, "no refused or abandoned order was charged", "%d such orders" % len(not_paid))
approved = (metric_sum(PAYMENT, "gocart_charges", 'status="approved"') or 0) - base_approved
check(approved == len(confirmed), "the ledger holds exactly one approved charge per confirmed order",
      "%d approved charges added, %d confirmed orders" % (approved, len(confirmed)))

# 4. stock
code, prod = call("GET", "%s/products/%s" % (PRODUCT, pid))
left = (prod or {}).get("stock")
check(left == STOCK - len(confirmed), "stock sold equals orders confirmed (nothing oversold, nothing leaked)",
      "started %d, confirmed %d, left %s" % (STOCK, len(confirmed), left))

# 5. the Order service's own count, after it was killed and replayed its log
total = (metric_sum(ORDER, "gocart_orders") or 0) - base_orders
check(total == len(order_ids), "the Order service's read model agrees with what customers were told",
      "%d orders in the read model, %d placed" % (total, len(order_ids)))
check(not unexpected, "no request got an unexpected status (500 and so on)", "%d did" % len(unexpected) if unexpected else "only 200, 201, 202, 402, 409 and 5xx-unavailable")

if problems:
    say("%sFAILED%s: %d check(s) did not hold" % (RED, END, len(problems)))
    for p in problems:
        print("   - " + p)
    sys.exit(1)
say("%sDone%s: %d orders through %d crashes; every order exactly once, every charge matched, no stock lost." % (GREEN, END, len(orders), len(victims)))
