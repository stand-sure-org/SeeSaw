# Vendored gitleaks rules

- Source: https://github.com/gitleaks/gitleaks, tag `v8.30.1`
  (commit `83d9cd684c87d95d656c1458ef04895a7f1cbd8e`), file `config/gitleaks.toml`.
- License: MIT, see `LICENSE` (Copyright (c) 2019 Zachary Rice). The file is unmodified.
- Used by `seesaw.privacy.scrubber`; scrubber version string `gitleaks-8.30.1+seesaw-2`.
- Update: `scripts/update-gitleaks.sh <path to a gitleaks checkout at the new tag>`, then bump
  `GITLEAKS_VERSION` in `seesaw/privacy/rules.py` and rerun the tests.
