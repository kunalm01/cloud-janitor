"""Check for load balancers that received no traffic."""

from __future__ import annotations

from cloud_janitor import pricing
from cloud_janitor.aws import RegionClients, metric_sum, paginate
from cloud_janitor.models import Finding, ScanContext

# CloudWatch namespace and traffic metric for each elbv2 load balancer type.
_ELBV2_TRAFFIC_METRIC = {
    "application": ("AWS/ApplicationELB", "RequestCount"),
    "network": ("AWS/NetworkELB", "NewFlowCount"),
    "gateway": ("AWS/GatewayELB", "NewFlowCount"),
}


def _finding(lb_type: str, lb_id: str, name: str, ctx: ScanContext) -> Finding:
    return Finding(
        check="elb-idle",
        resource_type=f"{lb_type.capitalize()} LB",
        resource_id=lb_id,
        name=name,
        region=ctx.region,
        monthly_cost=pricing.hourly_to_monthly(pricing.LOAD_BALANCER_HOUR[lb_type]),
        reason=f"Received no traffic in the last {ctx.idle_days} days",
        action="Delete it if nothing points at its DNS name",
        details={"type": lb_type},
    )


def idle_load_balancers(clients: RegionClients, ctx: ScanContext) -> list[Finding]:
    """Application, network, gateway, and classic load balancers with no traffic.

    The base hourly charge is reported as the cost. Capacity unit charges are close to zero
    for a load balancer with no traffic, so they are left out.
    """
    cloudwatch = clients("cloudwatch")
    findings = []

    for lb in paginate(clients("elbv2"), "describe_load_balancers", "LoadBalancers"):
        lb_type = lb.get("Type", "application")
        if lb_type not in _ELBV2_TRAFFIC_METRIC:
            continue
        namespace, metric = _ELBV2_TRAFFIC_METRIC[lb_type]
        # CloudWatch identifies the LB by the ARN suffix, e.g. "app/my-lb/50dc6c495c0c9188".
        dimension = lb["LoadBalancerArn"].split(":loadbalancer/", 1)[-1]
        traffic = metric_sum(
            cloudwatch, namespace, metric, [{"Name": "LoadBalancer", "Value": dimension}], ctx
        )
        if traffic == 0:
            findings.append(_finding(lb_type, lb["LoadBalancerArn"], lb["LoadBalancerName"], ctx))

    for lb in paginate(clients("elb"), "describe_load_balancers", "LoadBalancerDescriptions"):
        name = lb["LoadBalancerName"]
        traffic = metric_sum(
            cloudwatch,
            "AWS/ELB",
            "RequestCount",
            [{"Name": "LoadBalancerName", "Value": name}],
            ctx,
        )
        if traffic == 0:
            findings.append(_finding("classic", name, name, ctx))

    return findings
