# cloud-janitor

**For anyone who pays an AWS bill: find the resources you are paying for but not using, with a monthly price on each.**

[![CI](https://github.com/kunalm01/cloud-janitor/actions/workflows/ci.yml/badge.svg)](https://github.com/kunalm01/cloud-janitor/actions/workflows/ci.yml)

![A cloud-janitor report on a simulated AWS account: $832 a month across 16 idle or orphaned resources, with a cost breakdown and what to do about each](docs/demo.svg)

This is a simulated account, built in memory with no AWS involved.

## How it works

```mermaid
flowchart LR
    AWS[("Your AWS<br/>account")] -- "reads" --> GUARD["<b>1. Guard</b><br/>no changes"]
    GUARD --> CHECK["<b>2. 12 checks</b><br/>what is<br/>unused?"]
    CHECK --> PRICE["<b>3. Price</b><br/>per month"]
    PRICE --> OUT["<b>4. Report</b><br/>costliest<br/>first"]
    GUARD -. "a change" .-> STOP["Blocked before<br/>it is sent"]
```

**The one design decision that matters:** it cannot change your account. Every AWS client it creates carries a guard that allows 19 read operations and blocks the rest before the request is signed. [`iam-policy.json`](iam-policy.json) grants only the matching permissions, and a test keeps the two in step.

## What it shows

**On a real account**, with names and IDs redacted.

![cloud-janitor output from a real AWS account, listing the costliest findings with resource names and IDs redacted](docs/real-scan.png)

**Trying to change something.** The guard stops it (run against a simulated account, tracebacks trimmed).

```text
>>> ec2.delete_volume(VolumeId='vol-0example')
cloud_janitor.aws.ReadOnlyViolation: Blocked ec2:DeleteVolume; only reads are allowed
>>> ec2.terminate_instances(InstanceIds=['i-0example'])
cloud_janitor.aws.ReadOnlyViolation: Blocked ec2:TerminateInstances; only reads are allowed
>>> rds.delete_db_instance(DBInstanceIdentifier='example-db')
cloud_janitor.aws.ReadOnlyViolation: Blocked rds:DeleteDBInstance; only reads are allowed
```

## Limits

- Prices are estimates for ranking, not your bill. Most come from a built-in table of us-east-1 list prices.
- "Idle" means no traffic in the last 7 days unless you change it, so a monthly job or a brand-new resource can look idle.
- A snapshot copied from another region can look orphaned, because its source is not in this one.
- Buckets it is not allowed to read are passed over without a note.
- It does not check running servers for low use. It only reports; deleting is up to you.

## Run it

Python 3.10 or newer, and your usual AWS credentials.

```bash
pipx install git+https://github.com/kunalm01/cloud-janitor
cloud-janitor --profile my-account --all-regions
```

<details>
<summary>All checks, options, CI use and tests</summary>

| Check | Flags | Cost shown |
|---|---|---|
| `ebs-unattached` | Volumes attached to nothing | Volume price |
| `ebs-gp2` | gp2 volumes on running instances | The saving from gp3 |
| `snapshot-orphaned` | Old EBS snapshots whose volume is gone and no image uses | Snapshot storage |
| `ec2-stopped` | Instances stopped 30+ days | Their disks and Elastic IP |
| `eip-unassociated` | Elastic IPs attached to nothing | $3.65 a month each |
| `nat-idle` | NAT gateways that sent no traffic | $32.85 a month each |
| `elb-idle` | Load balancers with no traffic | Base hourly charge |
| `rds-idle` | Databases with no connections | Instance and storage |
| `rds-extended-support` | MySQL and PostgreSQL versions past, or within 180 days of, end of standard support | Extended support per vCPU |
| `rds-stopped` | Stopped databases, still paying for storage | Storage |
| `rds-snapshot-orphaned` | Old manual database snapshots whose database is gone | Backup storage |
| `s3-incomplete-uploads` | Uploads started 7+ days ago and never finished | S3 storage |

**Options**

| Option | Does |
|---|---|
| `-r REGION`, `--all-regions` | Choose where to scan |
| `-c CHECK`, `--exclude CHECK` | Choose what to check |
| `-d`, `--idle-days` | Days without traffic that count as idle (default 7, up to 455) |
| `--snapshot-age`, `--stopped-days`, `--upload-age` | Age limits |
| `--min-cost` | List only findings worth this much a month (default $5); totals include all |
| `-f table\|json\|csv\|markdown`, `-o FILE` | Output format and file |
| `--fail-over USD` | Exit with code 1 above this monthly waste |

**In CI**

```yaml
- run: pipx install git+https://github.com/kunalm01/cloud-janitor
- run: cloud-janitor --all-regions -d 30 --format markdown -o waste.md --fail-over 100
```

A check that AWS refuses is listed as skipped and the scan carries on. If every check fails, it exits with code 2.

**Idle database instance prices** come from the AWS Pricing API. Without `pricing:GetProducts` the finding says its price is an estimate.

**Tests**

```bash
pip install -e '.[dev]'
pytest                    # moto and stubbed AWS responses, no account needed
python scripts/demo.py    # rebuild the picture at the top
```

</details>

[MIT licence](LICENSE)
