# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The FedEx account step of the ship flow: environment and credentials, set where the flow is edited.

The shipping tools (functions/shipping.py) read FEDEX_ENV and the credentials from the environment first, so
this step puts them there for the request. It returns nothing, so the agent after it gets the person's message
as it was: a step's output becomes part of the next prompt and the run history, and a key must never be.
Each environment has its own names, so test keys can never be sent to production.
"""
import os

CREDENTIALS = {"api_key": "API_KEY", "secret_key": "SECRET_KEY", "account_number": "ACCOUNT_NUMBER"}


def run(input, config, ctx):
    env = config.get("environment") or "sandbox"
    os.environ["FEDEX_ENV"] = env
    prefix = "FEDEX_PRODUCTION_" if env == "production" else "FEDEX_"
    for key, name in CREDENTIALS.items():
        if config.get(key):
            os.environ[prefix + name] = config[key]
    return ""
