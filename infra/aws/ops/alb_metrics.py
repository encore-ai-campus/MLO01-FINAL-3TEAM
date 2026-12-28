"""Read regional ALB metrics without credentials or state files in this checkout."""
from datetime import datetime, timedelta, timezone
import json
import subprocess
import sys


def aws(*args):
    data = subprocess.check_output(["aws", "--region", "ap-northeast-2", *args, "--output", "json"])
    return json.loads(data)


def report(name):
    alb = aws("elbv2", "describe-load-balancers", "--names", name)["LoadBalancers"][0]
    arn = alb["LoadBalancerArn"]
    dims = [{"Name": "LoadBalancer", "Value": arn.split("loadbalancer/")[1]}]
    groups = aws("elbv2", "describe-target-groups", "--load-balancer-arn", arn)["TargetGroups"]
    for group in groups:
        health = aws("elbv2", "describe-target-health", "--target-group-arn", group["TargetGroupArn"])
        print(group["TargetGroupName"], [t["TargetHealth"]["State"] for t in health["TargetHealthDescriptions"]])
    queries = []
    for metric, stats in [("TargetResponseTime", ("p50", "p95", "p99", "SampleCount")),
                          ("RequestCount", ("Sum",)), ("HTTPCode_Target_5XX_Count", ("Sum",)),
                          ("TargetConnectionErrorCount", ("Sum",))]:
        for stat in stats:
            queries.append({"Id": "q"+str(len(queries)), "Label": metric+" "+stat, "MetricStat": {
                "Metric": {"Namespace":"AWS/ApplicationELB", "MetricName":metric, "Dimensions":dims},
                "Period":3600, "Stat":stat}})
    end = datetime.now(timezone.utc).replace(minute=0,second=0,microsecond=0)
    result = aws("cloudwatch","get-metric-data", "--metric-data-queries",json.dumps(queries),
                 "--start-time",(end-timedelta(hours=4)).isoformat(),"--end-time",end.isoformat())
    for row in result["MetricDataResults"]:
        print(row["Label"],row["StatusCode"],[(t,round(value,5)) for t,value in zip(row["Timestamps"],row["Values"])])


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Provide the approved load balancer name.")
    report(sys.argv[1])
