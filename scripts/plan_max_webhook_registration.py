from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict, dataclass
from urllib.parse import urlparse

if __package__:
    from scripts import register_max_webhook as canonical
else:  # direct execution: python scripts/plan_max_webhook_registration.py
    import register_max_webhook as canonical


@dataclass(frozen=True)
class MaxWebhookRegistrationPlan:
    ok: bool
    apply: bool
    public_base_url: str
    webhook_url: str
    token_configured: bool
    warnings: tuple[str, ...]
    errors: tuple[str, ...]


def _mask_configured(value: str | None) -> bool:
    return bool((value or "").strip())


def build_plan(*, public_base_url: str, token: str | None, apply: bool) -> MaxWebhookRegistrationPlan:
    base = (public_base_url or "").strip().rstrip("/")
    warnings: list[str] = []
    errors: list[str] = []
    parsed = urlparse(base)
    if not base:
        errors.append("public_base_url is required")
    elif parsed.scheme != "https":
        errors.append("public_base_url must use https")
    elif not parsed.netloc:
        errors.append("public_base_url must include host")
    if not _mask_configured(token):
        errors.append("MAX_BOT_TOKEN is not configured")
    if not apply:
        warnings.append("dry_run_only: pass --apply to delegate to the canonical MAX registrar")
    return MaxWebhookRegistrationPlan(
        ok=not errors,
        apply=bool(apply),
        public_base_url=base,
        webhook_url=f"{base}/webhooks/max" if base else "",
        token_configured=_mask_configured(token),
        warnings=tuple(warnings),
        errors=tuple(errors),
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Legacy MAX webhook planner; --apply delegates to the canonical registrar"
    )
    parser.add_argument("--public-base-url", default=os.getenv("MESSENGER_PUBLIC_BASE_URL", ""))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--timeout-sec", type=int, default=30)
    args = parser.parse_args()

    plan = build_plan(
        public_base_url=args.public_base_url,
        token=os.getenv("MAX_BOT_TOKEN"),
        apply=args.apply,
    )
    if not plan.ok:
        print(json.dumps(asdict(plan), ensure_ascii=False, indent=2))
        return 2

    if not args.apply:
        print(json.dumps(asdict(plan), ensure_ascii=False, indent=2))
        return 0

    report = canonical.run_registration(
        apply=True,
        timeout_sec=int(args.timeout_sec),
        public_base_url=args.public_base_url,
    )
    print(json.dumps(asdict(report), ensure_ascii=False, sort_keys=True))
    return 0 if report.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
