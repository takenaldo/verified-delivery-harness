import os
from standardwebhooks.webhooks import Webhook

wh = Webhook(os.environ["HARNESS_AUTH_SECRET"])  # whsec_…
wh.verify(raw_body, request.headers)  # raises if the signature or timestamp is wrong