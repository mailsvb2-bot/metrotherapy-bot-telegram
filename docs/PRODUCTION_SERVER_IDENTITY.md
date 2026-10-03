# Canonical Metrotherapy production server

Metrotherapy has exactly one production server:

- **IPv4:** `147.45.146.112`
- **Role:** canonical production server for Metrotherapy
- **Policy:** the Metrotherapy project, production runtime, deploy worker, production database operations, backups, and production self-hosted infrastructure must not be deployed to or operated from any other server.

The production server also carries a local identity marker:

```text
/etc/metrotherapy/SERVER_IDENTITY
```

Production deployment paths fail closed through `scripts/assert_canonical_production_server.sh`. The guard checks the host's global IPv4 interfaces and requires `147.45.146.112` exactly.

This rule is intentionally not applied to developer laptops, GitHub-hosted CI, or isolated test environments. It applies to server installation and production deployment entrypoints.
