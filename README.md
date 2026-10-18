<div align="center">

# cloud-janitor

**Your AWS account has leftovers. This finds them and puts a price on each one.**

[![CI](https://github.com/kunalm01/cloud-janitor/actions/workflows/ci.yml/badge.svg)](https://github.com/kunalm01/cloud-janitor/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Read-only](https://img.shields.io/badge/AWS-read--only-FF9900?logo=amazonaws&logoColor=white)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

<img src="docs/demo.svg" alt="cloud-janitor scanning two regions of a simulated account and finding $832 a month of idle resources" width="100%">

<sub>A scan of a simulated account. Rebuild it any time with <code>python scripts/demo.py</code>.</sub>

</div>

## Why

Long-lived AWS accounts collect junk. A volume outlives its instance. A staging VPC keeps its NAT gateway. A database sits on a version AWS now charges extra to support. Nothing breaks, so nobody notices. The bill just grows a little every month.

cloud-janitor lists every one of those resources in a single command, ranked by what it costs you.

## On a real account

<img src="docs/real-scan.png" alt="cloud-janitor output from a real AWS account: $207 a month across 45 findings in 17 regions, listing the 7 worth $15 a month or more, with resource names and IDs redacted" width="100%">

<sub><code>-d 30 --min-cost 15</code> on a real account: 45 findings across 17 regions, the 7 biggest listed. Names, IDs and the account number are redacted.</sub>

## What it catches

| Check | Flags | Cost shown |
|---|---|---|
| `ebs-unattached` | Volumes attached to nothing | Volume price |
| `ebs-gp2` | gp2 volumes on running instances, which cost 20% less as gp3 | The saving |
| `snapshot-orphaned` | EBS snapshots older than 180 days whose volume is gone and no AMI uses | Snapshot storage |
| `ec2-stopped` | Instances stopped 30+ days that still pay for disks and IPs | Their EBS + IPv4 |
| `eip-unassociated` | Elastic IPs attached to nothing | $3.65 a month each |
| `nat-idle` | NAT gateways that sent no traffic in the lookback window | $32.85 a month each |
| `elb-idle` | ALB, NLB, GWLB and Classic LBs with no traffic in the window | $9 to $18 a month each |
| `rds-idle` | Databases with zero connections in the window | Instance + storage |
| `rds-extended-support` | Databases on a major version past, or within 180 days of, the end of standard support | Extended support per vCPU |
| `rds-stopped` | Stopped databases, which still pay for storage and restart on their own after 7 days | Storage |
| `rds-snapshot-orphaned` | Manual DB snapshots older than 180 days whose database is deleted | Backup storage |
| `s3-incomplete-uploads` | Multipart uploads abandoned for 7+ days, invisible in the console but billed | S3 storage |

Every finding says why it was flagged and what to do next. No resource is counted twice. A gp2 disk on a stopped instance shows up once, under `ec2-stopped`.

## Quick start

```bash
pipx install git+https://github.com/kunalm01/cloud-janitor
cloud-janitor --profile my-account --all-regions
```

It picks up your usual AWS credentials (profiles, SSO, env vars, instance roles).

## Read-only, enforced

cloud-janitor never changes your account, and you don't have to take that on trust.

- **An allowlist of 19 read operations.** Every AWS client carries a guard that blocks any call outside a fixed list of `Describe*`, `List*` and `Get*` operations. A blocked call stops before the request is signed, so nothing reaches AWS.
- **Tested both ways.** The test suite tries deletes, terminations, releases, modifications and metric writes, and checks each one is blocked. It also records every call a full scan makes and checks it matches the allowlist.
- **Least privilege.** [`iam-policy.json`](iam-policy.json) grants the matching 18 IAM actions and nothing else, and a test keeps it in step with the code. The AWS managed `ReadOnlyAccess` policy works too.

The only file it ever writes is the report you ask for with `-o`.

## Usage

```bash
cloud-janitor -r us-east-1 -r eu-west-1              # choose regions
cloud-janitor --all-regions -c rds-idle -c nat-idle  # choose checks
cloud-janitor --exclude ebs-gp2                      # skip a check
cloud-janitor --list-checks
```

**Lookback and age limits.** Every report prints the limits it used.

| Option | Default | Controls |
|---|---|---|
| `-d`, `--idle-days` | 7 | Days of zero traffic before a NAT gateway, load balancer or database counts as idle. Try `-d 30` or `-d 60` for a stricter test (up to 455). |
| `--snapshot-age` | 180 | Age at which EBS and RDS snapshots are flagged |
| `--stopped-days` | 30 | How long an EC2 instance must be stopped |
| `--upload-age` | 7 | Age at which an unfinished S3 upload is flagged |

**Focus on big savings.** `--min-cost` (default $5) lists only findings worth at least that much a month. Smaller ones still count in the totals and the breakdown, and one line says how many were left out and what they add up to. Use `--min-cost 0` to list everything or `--min-cost 25` for just the big items.

**Reports.** Pass `--format` with `table` (the default), `json`, `csv` or `markdown`. Add `-o report.md` to write the report to a file.

**In CI.** `--fail-over 100` exits with code 1 once estimated waste passes $100 a month. Run it weekly and post the Markdown report to an issue:

```yaml
- run: pipx install git+https://github.com/kunalm01/cloud-janitor
- run: cloud-janitor --all-regions -d 30 --format markdown -o waste.md --fail-over 100
```

A missing permission never stops the scan. The affected check is skipped for that region, and the report says so. If every check fails, for example because credentials expired, it exits with code 2 instead of reporting a clean account.

## How it works

Each check is a short function in [`checks/`](src/cloud_janitor/checks) that pages through one AWS API and returns findings. Idle detection reads CloudWatch. AWS publishes no datapoints for a resource with no traffic, so an empty window means idle. Regions are scanned in parallel.

**Prices.** Storage, IPs, NAT gateways and load balancers use a table of us-east-1 list prices in [`pricing.py`](src/cloud_janitor/pricing.py), which lands within about 20% elsewhere. Database instances vary too much for a table, so their price comes live from the AWS Pricing API. Without `pricing:GetProducts` the tool falls back to a rough estimate and says "Price is an estimate" on that finding.

**Support dates.** Whether a database version has left standard support comes from AWS itself (`DescribeDBMajorEngineVersions`), so it never goes stale. The extended support charge uses AWS's published per-vCPU rates: $0.10 per vCPU-hour for the first two years, $0.20 from the third.

## Development

```bash
git clone https://github.com/kunalm01/cloud-janitor && cd cloud-janitor
python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest                    # 153 tests against moto and stubbed AWS responses
ruff check . && ruff format --check .
python scripts/demo.py    # rebuild docs/demo.svg
```

A new check is one function plus one line in [`checks/__init__.py`](src/cloud_janitor/checks/__init__.py). If it needs a new AWS call, add it to the allowlist in [`aws.py`](src/cloud_janitor/aws.py) and to `iam-policy.json`.

## License

[MIT](LICENSE)
