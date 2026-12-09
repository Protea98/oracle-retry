# oracle-retry

Keeps trying to create a free Oracle Cloud server (2 OCPU / 12 GB Ampere) every 60 seconds until capacity is available, then switches itself off.

No keys are stored here: they live in this repo's GitHub Actions secrets and are never printed.
