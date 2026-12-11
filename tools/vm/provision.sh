#!/usr/bin/env bash
# Create the live-harness VM in Mumbai: key pair, SSH-only security group (your current IP), c7i.4xlarge,
# Ubuntu 24.04, 100 GB encrypted gp3, IMDSv2. Idempotent: reuses what already exists (tag Name=rumik-evals).
#   AWS_PROFILE=rumik-evals tools/vm/provision.sh
set -euo pipefail
REGION=${REGION:-ap-south-1}
NAME=${NAME:-rumik-evals}
TYPE=${TYPE:-c7i.4xlarge}
KEY=~/.ssh/${NAME}.pem
HERE=$(cd "$(dirname "$0")" && pwd)
aws() { command aws --region "$REGION" "$@"; }

if ! aws ec2 describe-key-pairs --key-names "$NAME" >/dev/null 2>&1; then
  aws ec2 create-key-pair --key-name "$NAME" --key-type ed25519 --query KeyMaterial --output text > "$KEY"
  chmod 400 "$KEY"
fi
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
SG=$(aws ec2 describe-security-groups --filters Name=group-name,Values="$NAME" Name=vpc-id,Values="$VPC" \
      --query 'SecurityGroups[0].GroupId' --output text)
if [ "$SG" = "None" ]; then
  SG=$(aws ec2 create-security-group --group-name "$NAME" --description "SSH only, for $NAME" --vpc-id "$VPC" \
        --query GroupId --output text)
fi
MYIP=$(curl -fsS https://checkip.amazonaws.com | tr -d '\n')
aws ec2 authorize-security-group-ingress --group-id "$SG" --protocol tcp --port 22 --cidr "$MYIP/32" >/dev/null 2>&1 || true
ID=$(aws ec2 describe-instances --filters Name=tag:Name,Values="$NAME" \
      Name=instance-state-name,Values=pending,running,stopping,stopped --query 'Reservations[0].Instances[0].InstanceId' --output text)
if [ "$ID" = "None" ]; then
  AMI=$(aws ssm get-parameter --name /aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id \
         --query Parameter.Value --output text)
  ID=$(aws ec2 run-instances --image-id "$AMI" --instance-type "$TYPE" --key-name "$NAME" --security-group-ids "$SG" \
        --metadata-options HttpTokens=required,HttpEndpoint=enabled \
        --block-device-mappings 'DeviceName=/dev/sda1,Ebs={VolumeSize=100,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}' \
        --user-data "file://$HERE/bootstrap.sh" \
        --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$NAME}]" "ResourceType=volume,Tags=[{Key=Name,Value=$NAME}]" \
        --query 'Instances[0].InstanceId' --output text)
else
  aws ec2 start-instances --instance-ids "$ID" >/dev/null || true
fi
aws ec2 wait instance-running --instance-ids "$ID"
IP=$(aws ec2 describe-instances --instance-ids "$ID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "instance $ID  ip $IP  key $KEY"
echo "ssh -i $KEY ubuntu@$IP"
echo "desktop: ssh -i $KEY -L 6080:127.0.0.1:6080 ubuntu@$IP   then open http://localhost:6080/vnc.html"
