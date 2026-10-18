"""Checks for Elastic IPs and NAT gateways."""

from __future__ import annotations

from cloud_janitor import pricing
from cloud_janitor.aws import RegionClients, metric_sum, paginate
from cloud_janitor.models import Finding, ScanContext, name_tag


def unassociated_elastic_ips(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """Elastic IPs with no association are billed hourly like any public IPv4 address."""
    monthly = pricing.hourly_to_monthly(pricing.PUBLIC_IPV4_HOUR)
    findings = []
    for addr in clients("ec2").describe_addresses().get("Addresses", []):
        if addr.get("AssociationId") or addr.get("InstanceId") or addr.get("NetworkInterfaceId"):
            continue
        findings.append(
            Finding(
                check="eip-unassociated",
                resource_type="Elastic IP",
                resource_id=addr.get("AllocationId", addr["PublicIp"]),
                name=name_tag(addr.get("Tags")),
                region=ctx.region,
                monthly_cost=monthly,
                reason=f"{addr['PublicIp']} is not associated with anything",
                action="Release it",
                details={"public_ip": addr["PublicIp"]},
            )
        )
    return findings


def idle_nat_gateways(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """NAT gateways that sent zero bytes to any destination over the last `idle_days` days."""
    cloudwatch = clients("cloudwatch")
    filters = [{"Name": "state", "Values": ["available"]}]
    findings = []
    for nat in paginate(clients("ec2"), "describe_nat_gateways", "NatGateways", Filter=filters):
        nat_id = nat["NatGatewayId"]
        sent = metric_sum(
            cloudwatch,
            "AWS/NATGateway",
            "BytesOutToDestination",
            [{"Name": "NatGatewayId", "Value": nat_id}],
            ctx,
        )
        if sent > 0:
            continue
        findings.append(
            Finding(
                check="nat-idle",
                resource_type="NAT gateway",
                resource_id=nat_id,
                name=name_tag(nat.get("Tags")),
                region=ctx.region,
                monthly_cost=pricing.hourly_to_monthly(pricing.NAT_GATEWAY_HOUR),
                reason=f"Sent no traffic in the last {ctx.idle_days} days",
                action="Delete it and release its Elastic IP",
                details={"vpc_id": nat.get("VpcId")},
            )
        )
    return findings
