# TrackRat V2 Infrastructure

Simplified GCP infrastructure using Managed Instance Groups with Container-Optimized OS, persistent disks, and a Cloudflare Tunnel in front of the API.

## Architecture

```
                                    ┌─────────────────────────────┐
                                    │      Cloud Build            │
                                    │  (CI/CD Pipelines)          │
                                    └──────────────┬──────────────┘
                                                   │
                                                   ▼
┌─────────────┐    ┌─────────────────────────────────────────────────────────┐
│   Client    │    │                    Google Cloud Platform                 │
│  (HTTPS)    │    │                                                          │
└──────┬──────┘    │                                                          │
       ▼           │                                                          │
┌─────────────┐    │  Cloudflare Tunnel: an outbound connection opened by     │
│ Cloudflare  │◀═══╪═ the cloudflared container below. No inbound port,       │
│ edge (TLS)  │    │  no Google load balancer.                                │
└─────────────┘    │                                                          │
                   │  ┌─────────────────────────────────────────────────┐    │
                   │  │         Managed Instance Group (MIG)            │    │
                   │  │  • Container-Optimized OS                       │    │
                   │  │  • Spot VMs in staging (cost savings)           │    │
                   │  │  • Auto-healing with health checks              │    │
                   │  │  ┌───────────────────────────────────────────┐  │    │
                   │  │  │  Docker Compose                           │  │    │
                   │  │  │  ├── PostgreSQL Container                 │  │    │
                   │  │  │  ├── TrackRat API Container               │  │    │
                   │  │  │  └── cloudflared (Cloudflare Tunnel)      │  │    │
                   │  │  └───────────────────────────────────────────┘  │    │
                   │  └─────────────────────┬───────────────────────────┘    │
                   │                        │                                 │
                   │                        ▼                                 │
                   │  ┌─────────────────────────────────────────────────┐    │
                   │  │          Persistent Disk (pd-balanced)          │    │
                   │  │  • PostgreSQL data (/mnt/disks/data/pgdata)    │    │
                   │  │  • Application logs                             │    │
                   │  │  • Daily snapshots (7-day retention)            │    │
                   │  └─────────────────────────────────────────────────┘    │
                   │                                                          │
                   │  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐   │
                   │  │Secret Manager│  │  Artifact    │  │  GCS Deploy  │   │
                   │  │  (9 secrets) │  │  Registry    │  │    Bucket    │   │
                   │  └──────────────┘  └──────────────┘  └──────────────┘   │
                   └──────────────────────────────────────────────────────────┘
```

### Frontend Topology (Cloudflare Tunnel)

**Both** environments are served by a Cloudflare Tunnel: staging via `staging-api.trackrat.net`, production via `apiv2.trackrat.net`. There is no Google load balancer. The per-environment API load balancer, its consolidation into the webpage LB (`RUNBOOK-lb-consolidation.md`) and the move to the tunnel (`RUNBOOK-cloudflare-cutover.md`) are history; the last LB resources and the `consolidate_api_lb` / `frontend_via_cloudflare` switches that gated them were removed in issue #1764. HSTS with `preload` used to come from the LB's `custom_response_headers` and now comes from `webpage_v2/public/_headers`.

Two resources look like load balancer leftovers and are **not**: `google_compute_health_check.trackrat` (`compute.tf`) drives the MIG's `auto_healing_policies`, and `google_compute_firewall.allow_health_checks` (`network.tf`) lets those probes reach port 8000. Deleting either breaks auto-healing silently — nothing fails until an instance wedges and is not replaced.

One committed-default switch remains in `terraform/variables.tf` (flipped via the committed default, not `-var`, so push-triggered applies stay consistent):

- **`enable_cloudflare_tunnel`** (default `true` since the staging pilot; originally `false`): master on/off switch for the **`cloudflared` connector itself** (issue #1578). It is global, and activation also requires the per-environment secret; both `trackrat-cloudflare-tunnel-token-staging` and `-production` now exist, so both environments run a connector. The connector lives in an isolated `backend_v2/docker-compose.tunnel.yml`; the startup script (`compute.tf`) brings `db`/`api` up from `docker-compose.yml` alone, then starts `cloudflared` in a separate, **non-fatal** `up` only when this flag is `true` **and** the `trackrat-cloudflare-tunnel-token-<env>` secret is present. Because the connector is never gated on secret-existence alone and never shares the api/db bring-up, a dormant/invalid token can no longer crash-loop it or abort the API. The on/off state is committed here, not only in Secret Manager IAM. With no load balancer left, flipping this to `false` takes the API offline. The connector config download **fails closed** (issue #1594): startup clears any tunnel file left on the persistent disk by a prior boot, downloads to a unique temp file, validates it with `compose config`, and only then installs it — so a failed or malformed download leaves the connector off (with a `WARN` in `/var/log/startup.log`) instead of launching a stale definition.
### Disabled transit data sources

- **`disabled_data_sources`** (`map(list(string))`, keyed by environment): the `TRACKRAT_DISABLED_DATA_SOURCES` value rendered into each workspace's `.env`. A disabled source is skipped for collection, schedule generation, GTFS refresh, and service-alert polling, and is filtered out of API responses. Keyed by environment (issue #1634) so a source can be soaked in staging while production stays dark; it was previously a single literal in `compute.tf` shared by both workspaces, which made a staging-only soak arm the next production apply. Same committed-default discipline as the switches above. Runbook: `RUNBOOK-data-source-flags.md`.

## Prerequisites

### Required Secrets (create manually before terraform apply)

```bash
# Create secrets in Secret Manager
gcloud secrets create trackrat-db-password --data-file=-
gcloud secrets create trackrat-njt-api-token --data-file=-
gcloud secrets create trackrat-apns-team-id --data-file=-
gcloud secrets create trackrat-apns-key-id --data-file=-
gcloud secrets create trackrat-apns-bundle-id --data-file=-
gcloud secrets create trackrat-apns-auth-key --data-file=-
gcloud secrets create trackrat-wmata-api-key --data-file=-
gcloud secrets create trackrat-metra-api-token --data-file=-
```

Each environment also needs its Cloudflare Tunnel token secret, `trackrat-cloudflare-tunnel-token-<env>`, created manually (`RUNBOOK-cloudflare-cutover.md`). Terraform does not create the secret but does grant the VM service account access to it (`secrets.tf`), so the apply fails if it is missing.

### Terraform State Bucket

```bash
# Create state bucket (one-time setup)
gsutil mb -l us-east4 gs://trackrat-v2-terraform-state
gsutil versioning set on gs://trackrat-v2-terraform-state
```

## Environments

| Environment | Domain | Workspace | Branch Trigger |
|-------------|--------|-----------|----------------|
| Staging | staging-api.trackrat.net | staging | main |
| Production | apiv2.trackrat.net | production | production |

## Deployment

### Terraform (Infrastructure Changes)

```bash
cd terraform

# Initialize and select workspace
terraform init
terraform workspace select staging  # or: terraform workspace new staging

# Plan and apply
terraform plan -var="environment=staging"
terraform apply -var="environment=staging"

# Production
terraform workspace select production
terraform plan -var="environment=production"
terraform apply -var="environment=production"
```

### Application Deployment (via Cloud Build)

Deployments are triggered automatically:
- **Push to `main`** → Staging deployment (clones production disk for testing)
- **Push to `production`** → Production deployment (scales down staging after success)

Manual trigger:
```bash
# Staging
gcloud builds submit --config=cloudbuild-staging.yaml .

# Production
gcloud builds submit --config=cloudbuild.yaml .
```

### Webpage Deployment

The React webpage (`webpage_v2/`) deploys separately from the API via its own Cloud Build triggers (defined in `terraform-webpage/`), to **Cloudflare Workers Static Assets** (issue #1713):
- **Push to `main`** (with `webpage_v2/` or `cloudbuild-webpage-staging.yaml` changes) → `trackrat-webpage-staging` trigger → Worker `trackrat-webpage-staging` (`staging.trackrat.net`)
- **Push to `production`** (with `webpage_v2/` or `cloudbuild-webpage.yaml` changes) → `trackrat-webpage-production` trigger → Worker `trackrat-webpage-production` (`trackrat.net` / `www.trackrat.net`). Since issue #1763 the pipeline no longer syncs to `gs://trackrat-webpage-production`; Terraform no longer declares the bucket, which is deleted by the manual apply in `RUNBOOK-cloudflare-cutover.md` P5 step 6

Each cloudbuild file is in its own trigger's path filter because it bakes `_API_BASE_URL` into the bundle as `VITE_API_BASE_URL` at build time — editing that substitution alone must redeploy, or the live site keeps calling the previous API host.

Worker names, custom domains and the SPA fallback live in `webpage_v2/wrangler.jsonc`; serving policy (cache headers, HSTS, the AASA `application/json` content type) lives in `webpage_v2/public/_headers`. Neither is in the pipeline. There is deliberately **no** `_redirects` file — `assets.not_found_handling` already covers deep links, and a catch-all would shadow real assets. `webpage_v2/vite.config.test.ts` pins the header policy against a real build.

The site is assets-only (no `main` in `wrangler.jsonc`), so no Worker script runs and no request is billed as an invocation.

Deploys need two secrets, read by both triggers from Secret Manager:
`cloudflare-workers-api-token` (*Workers Scripts: Edit* on the account, plus *Workers Routes: Edit* on the trackrat.net zone for the custom domains) and `cloudflare-account-id`. The Cloud Build service account (`trackrat-staging@trackrat-v2.iam.gserviceaccount.com`, used by both webpage triggers) needs `roles/secretmanager.secretAccessor` on each.

Manual deploy from the repo root:
```bash
./scripts/deploy-webpage.sh [staging|production] [--cloudflare-only] [--dry-run]
```
Requires `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` in the environment. There is no destination override: the target Worker comes from `wrangler.jsonc`.

The `production` Worker's custom domains serve `trackrat.net` and `www.trackrat.net` directly, with no GCS fallback (the load balancer was deleted 2026-08-08), so a manual production run deploys the local build straight to the live site. The script always refuses a bare `production` run and requires `--cloudflare-only` to acknowledge that; the normal path is pushing to the `production` branch so Cloud Build builds from committed source.

## Key Configuration

### Variables (terraform/variables.tf)

| Variable | Default | Description |
|----------|---------|-------------|
| `project_id` | trackrat-v2 | GCP project |
| `region` | us-east4 | GCP region |
| `zone` | us-east4-a | GCP zone |
| `machine_type` | t2d-standard-1 | VM machine type, shared by staging and production |
| `disk_size_gb` | 50 | Persistent data disk size (grown from 40 in issue #1828). Never lower it: a decrease would replace the Postgres data disk, which `prevent_destroy` (issue #1917) now turns into a failed apply. The 20 GB boot disk is fixed in `compute.tf` (issue #1879) |
| `snapshot_retention_days` | 7 | Snapshot retention period |
| `environment` | *(required)* | Workspace environment; validated to `staging` or `production` |
| `domain` | `""` | Overrides the derived public API hostname when set |
| `disabled_data_sources` | `{staging = [BART, WMATA, MBTA, METRA], production = [BART, WMATA, MBTA, METRA]}` | Per-environment `TRACKRAT_DISABLED_DATA_SOURCES`; see the section above |
| `alert_email` | trackrat@andymartin.cc | Destination for monitoring alert notifications |
| `enable_cloudflare_tunnel` | true | Master on/off switch for the `cloudflared` connector itself. Activation requires this flag **and** the `trackrat-cloudflare-tunnel-token-<env>` secret; both environments now have one, so both run a connector. Flip via a committed default, not `-var`. |

**Note:** Staging and production are kept in sync on resources — same `machine_type` (`t2d-standard-1`, 1 vCPU / 4 GB), same disk size, same MIG target size — so staging is a faithful rehearsal of production and a sizing change reaches both environments at once. The **only** intended divergence is the provisioning model: staging uses spot VMs for cost savings, production uses on-demand VMs for stability. Size changes go in the shared `machine_type` variable, not a per-environment override.

### Outputs

```bash
terraform output api_url                # HTTPS API endpoint
terraform output artifact_registry_url  # Docker registry URL
terraform output mig_name               # Managed instance group name
terraform output service_account_email  # VM service account
terraform output deploy_bucket          # GCS bucket for deployment artifacts
```

## Operations

### SSH Access (IAP Tunnel Only)

```bash
# Find instance name
gcloud compute instances list --filter="name~trackrat"

# SSH via IAP
gcloud compute ssh INSTANCE_NAME --zone=us-east4-a --tunnel-through-iap
```

### View Logs

```bash
# Startup script logs (on instance)
sudo cat /var/log/startup.log

# Container logs (on instance)
cd /mnt/disks/data/compose
/mnt/disks/data/bin/docker-compose logs -f

# Cloud Logging
gcloud logging read "resource.type=gce_instance AND resource.labels.instance_id=INSTANCE_ID" --limit=50
```

### Disk Management

```bash
# List snapshots
gcloud compute snapshots list --filter="sourceDisk~trackrat"

# Create manual snapshot
gcloud compute snapshots create manual-backup-$(date +%Y%m%d) \
  --source-disk=trackrat-production-data \
  --source-disk-zone=us-east4-a

# Restore from snapshot (requires stopping MIG first)
gcloud compute instance-groups managed resize trackrat-production-mig --size=0 --zone=us-east4-a
gcloud compute disks delete trackrat-production-data --zone=us-east4-a
gcloud compute disks create trackrat-production-data \
  --source-snapshot=SNAPSHOT_NAME \
  --zone=us-east4-a \
  --type=pd-balanced
gcloud compute instance-groups managed resize trackrat-production-mig --size=1 --zone=us-east4-a
```

### Shrinking / retyping the data disk (destructive — production first)

GCP persistent disks **cannot be shrunk in place**, and a snapshot can only be
restored to a disk **≥** the source size — so reducing the data disk (e.g. 60GB →
40GB) or changing its type (`pd-ssd` → `pd-balanced`, immutable) requires a manual
copy-out / recreate / copy-back that preserves the canonical disk name. Only
`pgdata` holds irreplaceable state; the startup script rebuilds `bin/`, `compose/`,
`.env`, `.docker`, and `logs/` on every boot.

**Order matters: migrate production before staging.** Staging's disk is cloned from
a production snapshot on every deploy (`cloudbuild-staging.yaml`), and you cannot
create a 40GB disk from a 60GB snapshot. Once production is at 40GB, staging inherits
the new **size** automatically on its next deploy (the clone passes no `--size`).
The clone's **type**, however, is hardcoded (`--type=pd-balanced` in
`cloudbuild-staging.yaml`), so that line must be kept in sync with the disk type
in `storage.tf` — otherwise staging keeps recreating a disk of the old type and
never matches production.

**Terraform sequencing:** perform the manual migration to the *exact* target
(size + type + same name) **before** merging the matching `variables.tf` /
`storage.tf` change. Otherwise the next `cloudbuild-terraform` apply sees a `size`
decrease / `type` change, which would destroy+recreate the live database volume;
`google_compute_disk.data` has `prevent_destroy = true` (#1917), so that apply now
fails instead, blocking the deploy pipeline until the config matches. After the
manual migration, the merged config matches reality and `terraform plan` is a no-op
for the disk.

```bash
ZONE=us-east4-a
DISK=trackrat-production-data
MIG=trackrat-production-mig
BUCKET=trackrat-v2-deploy-production

# 1. Safety snapshot (in addition to the daily auto-snapshot)
gcloud compute snapshots create ${DISK}-premigrate-$(date +%Y%m%d) \
  --source-disk=$DISK --source-disk-zone=$ZONE

# 2. Quiesce Postgres cleanly on the running instance (start of downtime)
#    SSH to the instance, then:
#    cd /mnt/disks/data/compose && /mnt/disks/data/bin/docker-compose stop

# 3. Detach the disk from production FIRST by scaling the MIG down.
#    A disk that is still attached read-write to the prod VM cannot be
#    attached to the utility VM, so this must happen before step 4.
gcloud compute instance-groups managed resize $MIG --size=0 --zone=$ZONE

# 4. Copy pgdata off the old disk via a temporary utility VM (Debian, same
#    zone). Attach $DISK (now free), mount it, and stage to GCS
#    (~26GB -> ~15GB compressed):
#    tar -C /mnt/disks/data -cf - pgdata | gzip | \
#      gsutil cp - gs://$BUCKET/pgdata-migrate.tgz
#    Then detach $DISK from the utility VM.

# 5. Delete the old disk and recreate it with the SAME name at the new size/type
gcloud compute disks delete $DISK --zone=$ZONE --quiet
gcloud compute disks create $DISK --size=40 --type=pd-balanced --zone=$ZONE

# 6. Restore pgdata onto the new disk via the same utility VM:
#    attach $DISK, mkfs.ext4 <dev>, mount, then:
#    gsutil cp gs://$BUCKET/pgdata-migrate.tgz - | tar -C /mnt/new -xzf - ; sync
#    Detach $DISK, then delete the utility VM.

# 7. Bring the MIG back up; startup script sees populated pgdata (no reformat)
gcloud compute instance-groups managed resize $MIG --size=1 --zone=$ZONE
# Verify: curl https://apiv2.trackrat.net/health/ready

# 8. Merge the matching variables.tf (disk_size_gb=40), storage.tf
#    (type="pd-balanced"), and cloudbuild-staging.yaml (--type=pd-balanced)
#    changes; terraform plan should show no disk changes.
#    A subsequent terraform apply re-attaches the snapshot schedule if needed.
```

**Backout:** as long as the pre-migration snapshot exists (manual snapshots are
not auto-deleted; policy snapshots follow `snapshot_retention_days`, default 7),
recreate `$DISK` from it at the original pre-migration size/type (e.g.
`--size=60 --type=pd-ssd` for the 2026-07 migration) and scale the MIG back up.

### Force Instance Replacement

```bash
# Rolling restart (pulls latest image)
gcloud compute instance-groups managed rolling-action restart \
  trackrat-staging-mig --zone=us-east4-a

# Replace instance (recreates from template)
gcloud compute instance-groups managed rolling-action replace \
  trackrat-staging-mig --zone=us-east4-a
```

## Cloud Build Pipelines

### cloudbuild-staging.yaml
1. Waits for any Terraform builds to complete
2. Builds and pushes Docker image
3. Uploads docker-compose.yml and docker-compose.tunnel.yml to GCS
4. Stops staging MIG (scale to 0) and clones production disk to staging (if production exists)
5. Starts staging MIG (scale to 1)

Steps 2–3 run while the current instance keeps serving (it only pulls images at boot), so a build/push/upload failure no longer leaves staging dark (#1992). The disk step traps its own failure and restores the MIG to size 1 while the staging disk exists; if the disk is gone it stays at 0 and prints the manual fix.

### cloudbuild.yaml (Production)
1. Waits for any Terraform builds to complete
2. Builds and pushes Docker image
3. Uploads docker-compose.yml and docker-compose.tunnel.yml to GCS
4. Rolling restart of production MIG
5. Scales down staging to 0 (cost savings)

### cloudbuild-terraform.yaml
1. Initializes Terraform
2. Selects workspace based on environment
3. Plans changes
4. Applies changes automatically

### GitHub Actions (pre-deploy gate)

Cloud Build does the deploying; `.github/workflows/ci-cd-v2.yml` is what gates the
change first. It runs on pushes to `main`/`production` and PRs to `main`, filtered to
`backend_v2/**`, `infra_v2/**`, `webpage_v2/**`, `scripts/**`,
`.github/workflows/ci-cd-v2.yml`, and `ios/TrackRat/Shared/RouteTopology.swift`. Jobs:
**Backend Tests**, **Terraform
Validation**, **Webpage Test & Build**, **Docker Build Test**, **CI Summary**.

Terraform Validation runs `terraform fmt -check -recursive` before `terraform init` and
`terraform validate` in `infra_v2/terraform` — an unformatted `.tf` file fails CI, so run
`terraform fmt -recursive` before pushing. `.github/workflows/ios-ci.yml` is the second
workflow and covers `ios/**` only.

## Cloud Functions

### feedback_notifier (Cloud Function)
Posts user feedback to Slack via webhook, then files a GitHub issue on
`trackrat-dev/TrackRat` for the same feedback.

**Trigger**: Pub/Sub message from application logs
**Secrets Required**: `slack-feedback-webhook`, `github-feedback-token`

```bash
# Deploy function
cd functions/feedback_notifier
gcloud functions deploy feedback-notifier \
  --runtime=python311 \
  --trigger-topic=user-feedback \
  --entry-point=notify_feedback
```

### train-follow-notifier (Cloud Run)
Posts a Slack message when a user follows a train (`notify_train_follow`). No push
notifications are sent from here — Live Activity and route-alert pushes come from the
backend's own APNS service.

Deployed as a Cloud Run service, triggered by Pub/Sub messages from the backend.
**Secret Required**: `slack-feedback-webhook`

## Cost Optimization

- **Spot VMs (staging only)**: ~60-70% cost reduction vs on-demand; production runs `STANDARD` for stability
- **Staging auto-shutdown**: Scales to 0 after production deploy
- **Single instance**: No redundancy, but auto-healing handles failures
- **30-day artifact cleanup**: Prevents registry bloat; the `production-latest` / `staging-latest` images the VMs boot from are always kept (issue #1892)
- **Regional resources**: All in us-east4 to minimize egress

## Troubleshooting

### Instance Won't Start
```bash
# Check serial port output
gcloud compute instances get-serial-port-output INSTANCE_NAME --zone=us-east4-a

# Common issues:
# - Disk still attached to old instance (wait or force detach)
# - Secret access denied (check IAM)
# - Docker image pull failed (check Artifact Registry permissions)
```

### Health Check Failing
```bash
# SSH to instance and check
curl http://localhost:8000/health/live

# Check container status
cd /mnt/disks/data/compose
/mnt/disks/data/bin/docker-compose ps
/mnt/disks/data/bin/docker-compose logs api
```

### Disk Not Mounting
```bash
# Check disk attachment
lsblk
ls -la /dev/disk/by-id/

# Check mount
mountpoint /mnt/disks/data
cat /var/log/startup.log | grep -i disk
```

## File Structure

```
infra_v2/
├── README.md                    # This file
├── RUNBOOK-data-source-flags.md # Enable/disable a transit data source per environment
├── RUNBOOK-lb-consolidation.md  # API + webpage LB consolidation cutover runbook
├── RUNBOOK-cloudflare-cutover.md  # Cloudflare Tunnel API-frontend cutover runbook
├── cloudbuild.yaml              # Production deployment pipeline
├── cloudbuild-staging.yaml      # Staging deployment pipeline
├── cloudbuild-terraform.yaml    # Terraform automation
├── cloudbuild-webpage.yaml      # Webpage production deployment
├── cloudbuild-webpage-staging.yaml  # Webpage staging deployment
├── functions/
│   ├── feedback_notifier/       # Slack + GitHub issue notification function
│   │   ├── main.py
│   │   ├── requirements.txt
│   │   └── test_main.py
│   └── train_follow_notifier/   # Train-follow Slack notification service
├── terraform-webpage/
│   └── main.tf                  # Webpage Cloud Build triggers only (GCS buckets removed, #1763). No load balancer — see "Frontend Topology"
└── terraform/
    ├── main.tf                  # Provider and backend config
    ├── variables.tf             # Input variables
    ├── outputs.tf               # Output values
    ├── apis.tf                  # GCP API enablement
    ├── compute.tf               # Instance template, MIG, health check
    ├── network.tf               # Firewall rules (incl. health-check probes for MIG auto-healing)
    ├── storage.tf               # Artifact Registry, persistent disk, GCS
    ├── secrets.tf               # Secret Manager refs, IAM, service account
    ├── metrics.tf               # Log-based metrics (9 google_logging_metric resources)
    ├── monitoring.tf            # Alerting policies and notification channels
    └── backup.tf                # Snapshot schedule and policy
```
