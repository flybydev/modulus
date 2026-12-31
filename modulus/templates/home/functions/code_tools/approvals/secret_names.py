# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Which files may hold secrets, by their names: as one pattern, and as globs for the programs that search."""

import re

# Files that hold secrets: reading one sends it to the model's provider, so the person is asked first. A name that only
# mentions secrets counts when its ending is one data is kept in: tokenizer.py, test_secrets.py and docs/secrets.md
# are code and text, and the bare words are in too many commands (`grep -rn secret src`). "token" has to end the name,
# in the singular: tokens.json and tokenizer_config.json are design tokens and a model's vocabulary.
_DATA_ENDINGS = ("json", "yaml", "yml", "toml", "ini", "cfg", "conf", "txt", "csv", "env", "properties", "xml", "plist")
_SECRET_DOTFILES = ("env", "netrc", "pgpass", "npmrc", "pypirc", "git-credentials", "htpasswd", "vault-token",
                    "s3cfg")
_KEY_ENDINGS = ("pem", "key", "p12", "pfx", "p8", "ppk", "jks", "keystore", "kdbx")
_KEY_COPIES = ("old", "bak", "backup", "orig")
SENSITIVE = re.compile(r"(^|/)(\.secrets|\.ssh|\.aws|\.gnupg|\.azure|\.kube|\.docker|\.config/gcloud|\.config/anthropic)(/|$)"
                       rf"|(^|/)\.({'|'.join(_SECRET_DOTFILES)})(\.[^/]*)?$|application_default_credentials"
                       rf"|\.({'|'.join(_KEY_ENDINGS)})$"
                       rf"|(^|/)id_(rsa|ed25519|ecdsa|dsa)([_-][^/.]*)?(\.({'|'.join(_KEY_COPIES)}))?$"
                       rf"|((secret|credential)[^/]*|token)\.({'|'.join(_DATA_ENDINGS)})$"
                       r"|(password|passwd)[^/]*\.(txt|csv)$|(service[-_]?account|firebase-adminsdk)[^/]*\.json$",
                       re.IGNORECASE)    # .ENV opens .env on macOS


# The same files as globs, for the programs that search (and id_rsa_work.pub or id_rsa_test.py: a glob can't tell them
# from id_rsa_work)
SENSITIVE_GLOBS = (
    *(f"**/{folder}{inside}" for folder in (".secrets", ".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker",
                                            ".config/gcloud", ".config/anthropic") for inside in ("", "/**")),
    *(f"**/.{name}{more}" for name in _SECRET_DOTFILES for more in ("", ".*")),
    "**/*application_default_credentials*", "**/*application_default_credentials*/**",
    *(f"**/*.{ending}" for ending in _KEY_ENDINGS),
    *(f"**/id_{kind}{more}" for kind in ("rsa", "ed25519", "ecdsa", "dsa")
      for more in ("", "[_-]*", *(f".{copy}" for copy in _KEY_COPIES))),
    *(f"**/*{word}.{ending}" for word in ("secret*", "credential*", "token") for ending in _DATA_ENDINGS),
    *(f"**/*{word}*.{ending}" for word in ("password", "passwd") for ending in ("txt", "csv")),
    *(f"**/*{word}*.json" for word in ("serviceaccount", "service[-_]account", "firebase-adminsdk")),
)
