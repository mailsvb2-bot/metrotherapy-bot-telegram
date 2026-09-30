# CI artifact storage policy

GitHub Actions logs, check conclusions and step summaries are the default evidence surface for successful CI runs.

Binary/file artifacts are diagnostic evidence and are failure-first:

- upload diagnostic artifacts when a job has failed;
- do not upload the same logs on every successful push/PR by default;
- keep the existing short three-day retention window;
- keep artifact upload non-blocking so a storage outage cannot replace the real test result.

For an intentional evidence collection run, set repository variable:

```text
CI_SUCCESS_ARTIFACTS_ENABLED=1
```

With that opt-in, successful runs upload the same diagnostic artifacts. Disable/remove the variable afterwards to return to the storage-safe default.

This policy applies to:

- regression and coverage diagnostics;
- static/security diagnostics;
- PostgreSQL/payment/concurrency probe logs;
- release-gate diagnostics;
- all-user-scenario logs;
- generated dependency-lock evidence.

Live messenger/device workflows intentionally do not upload authenticated browser/device artifacts at all.
