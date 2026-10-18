<div align="center">

# cloud-janitor

**Your AWS account has leftovers. This finds them and puts a price on each one.**

[![CI](https://github.com/kunalm01/cloud-janitor/actions/workflows/ci.yml/badge.svg)](https://github.com/kunalm01/cloud-janitor/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Read-only](https://img.shields.io/badge/AWS-read--only-FF9900?logo=amazonaws&logoColor=white)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

<img src="docs/demo.svg" alt="cloud-janitor scanning two regions and finding $333 a month of idle resources" width="100%">

<sub>A real scan of a simulated account. Rebuild it any time with <code>python scripts/demo.py</code>.</sub>

</div>

## Why

Long-lived AWS accounts collect junk. A volume outlives its instance. A staging VPC keeps its NAT gateway. Someone stops a build server "for now" and forgets it. Nothing breaks, so nobody notices. The bill just grows a few dollars at a time.

cloud-janitor lists every one of those resources in a single command, ranked by what it costs you.

## What it catches

| Check | Flags | Typical cost |
|---|---|---|
| `ebs-unattached` | Volumes attached to nothing | $0.08 to $0.125 per GiB-month |
| `ebs-gp2` | gp2 volumes on running instances that cost 20% less as gp3 | 20% of the volume |
| `snapshot-orphaned` | Snapshots older than 180 days whose volume is gone and no AMI uses | $0.05 per GiB-month |
| `ec2-stopped` | Instances stopped 30+ days that still pay for disks and IPs | Their EBS + IPv4 |
| `eip-unassociated` | Elastic IPs attached to nothing | $3.65 a month each |
| `nat-idle` | NAT gateways that sent zero bytes in 7 days | $32.85 a month each |
| `elb-idle` | ALB, NLB, GWLB and Classic LBs with zero traffic in 7 days | $9 to $18 a month each |

Every finding says why it was flagged and what to do next. No resource is counted twice. A gp2 disk on a stopped instance shows up once, under `ec2-stopped`.

## Quick start

```bash
pipx install git+https://github.com/kunalm01/cloud-janitor
cloud-janitor --profile my-account --all-regions
```

It picks up your usual AWS credentials (profiles, SSO, env vars, instance roles).

## Read-only, enforced

cloud-janitor never changes your account, and you don't have to take that on trust.

- **Nine operations, no more.** Every AWS client carries a guard that blocks any call outside a fixed allowlist of `Describe*` operations and `GetMetricStatistics`. A blocked call stops before the request is signed, so nothing reaches AWS.
- **Tested both ways.** The test suite tries deletes, terminations, releases and metric writes and checks that each one is blocked. It also records every call a full scan makes and checks it matches the allowlist exactly.
- **Least privilege.** [`iam-policy.json`](iam-policy.json) grants those nine actions and nothing else, and a test keeps it in step with the code. The AWS managed `ReadOnlyAccess` policy works too.

The only file it ever writes is the report you ask for with `-o`.

## Usage

```bash
cloud-janitor -r us-east-1 -r eu-west-1              # choose regions
cloud-janitor --all-regions -c nat-idle -c elb-idle  # choose checks
cloud-janitor --exclude ebs-gp2                      # skip a check
cloud-janitor --snapshot-age 90 --stopped-days 14 --idle-days 14
cloud-janitor --list-checks
```

**Reports.** Pass `--format` with `table` (the default), `json`, `csv` or `markdown`. Add `-o report.md` to write the report to a file.

**In CI.** `--fail-over 100` exits with code 1 once estimated waste passes $100 a month. Run it weekly and post the Markdown report to an issue:

```yaml
- run: pipx install git+https://github.com/kunalm01/cloud-janitor
- run: cloud-janitor --all-regions --format markdown -o waste.md --fail-over 100
```

A missing permission never stops the scan. The affected check is skipped for that region, and the report says so. If every check fails, for example because credentials expired, it exits with code 2 instead of reporting a clean account.

## How it works

Each check is a short function in [`checks/`](src/cloud_janitor/checks) that pages through one AWS API and returns findings. Idle detection reads CloudWatch. AWS publishes no datapoints for a resource with no traffic, so an empty week means idle. Regions are scanned in parallel.

Costs come from a table of us-east-1 on-demand prices in [`pricing.py`](src/cloud_janitor/pricing.py). Other regions usually land within 20%. That is close enough to rank findings and size the savings, and it saves you granting Pricing API access. Snapshot costs use the source volume size as an upper bound, since AWS bills only the changed blocks.

## Development

```bash
git clone https://github.com/kunalm01/cloud-janitor && cd cloud-janitor
python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest                    # 63 tests against moto, no AWS account needed
ruff check . && ruff format --check .
python scripts/demo.py    # rebuild docs/demo.svg
```

A new check is one function plus one line in [`checks/__init__.py`](src/cloud_janitor/checks/__init__.py).

## License

[MIT](LICENSE)
