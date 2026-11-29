#!/usr/bin/python
#
# G2-T1b stress (b) client_cancel (increment 5). Upstream Online Boutique v0.9.0's
# src/loadgenerator/locustfile.py (Apache-2.0, Copyright 2018 Google LLC), changed only so that
# from the unix time INJECT_AT on, every request carries a requests `timeout` drawn uniformly
# from [0.5, 2] x that endpoint's baseline p50 (TIMEOUT_P50_JSON, seconds, measured on the clean
# baseline's Envoy access log before this capture). A timed-out request closes its connection, so
# the frontend's request context is cancelled mid-flight at varying points of its call sequence.
# Before INJECT_AT and from TIMEOUT_UNTIL on, the behaviour is upstream's. Every timeout is logged as one JSON line.

import json
import os
import random
import time

from locust import HttpUser, TaskSet, between, events

INJECT_AT = float(os.environ.get("INJECT_AT", "inf"))
UNTIL = float(os.environ.get("TIMEOUT_UNTIL", "inf"))     # the window's end: upstream behaviour again
P50 = json.loads(os.environ.get("TIMEOUT_P50_JSON", "{}"))
SEED = os.environ.get("TIMEOUT_SEED")
rng = random.Random(int(SEED)) if SEED else random.Random()


def kw(endpoint):
    now = time.time()
    if now < INJECT_AT or now >= UNTIL or endpoint not in P50:
        return {}
    return {"timeout": rng.uniform(0.5, 2.0) * float(P50[endpoint])}


@events.request.add_listener
def _log_timeouts(request_type, name, response_time, response_length, exception=None, **_):
    if exception is not None and "timed out" in str(exception).lower():
        print(json.dumps({"t": time.time(), "event": "client_timeout", "method": request_type,
                          "name": name, "elapsed_ms": response_time}), flush=True)


products = [
    '0PUK6V6EV0',
    '1YMWWN1N4O',
    '2ZYFJ3GM2N',
    '66VCHSJNUP',
    '6E92ZMYYFZ',
    '9SIQT8TOJO',
    'L9ECAV7KIM',
    'LS4PSXUNUM',
    'OLJCESPC7Z']

def index(l):
    l.client.get("/", **kw("GET /"))

def setCurrency(l):
    currencies = ['EUR', 'USD', 'JPY', 'CAD']
    l.client.post("/setCurrency",
        {'currency_code': random.choice(currencies)}, **kw("POST /setCurrency"))

def browseProduct(l):
    l.client.get("/product/" + random.choice(products), **kw("GET /product"))

def viewCart(l):
    l.client.get("/cart", **kw("GET /cart"))

def addToCart(l):
    product = random.choice(products)
    l.client.get("/product/" + product, **kw("GET /product"))
    l.client.post("/cart", {
        'product_id': product,
        'quantity': random.choice([1,2,3,4,5,10])}, **kw("POST /cart"))

def checkout(l):
    addToCart(l)
    l.client.post("/cart/checkout", {
        'email': 'someone@example.com',
        'street_address': '1600 Amphitheatre Parkway',
        'zip_code': '94043',
        'city': 'Mountain View',
        'state': 'CA',
        'country': 'United States',
        'credit_card_number': '4432-8015-6152-0454',
        'credit_card_expiration_month': '1',
        'credit_card_expiration_year': '2039',
        'credit_card_cvv': '672',
    }, **kw("POST /cart/checkout"))

class UserBehavior(TaskSet):

    def on_start(self):
        index(self)

    tasks = {index: 1,
        setCurrency: 2,
        browseProduct: 10,
        addToCart: 2,
        viewCart: 3,
        checkout: 1}

class WebsiteUser(HttpUser):
    tasks = [UserBehavior]
    wait_time = between(1, 10)
