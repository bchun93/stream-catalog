#!/usr/bin/env bash
# Create the inbound ingestion queue and an S3 ObjectCreated notification
# for s3://$BUCKET/$INGEST_S3_PREFIX/$ASPERA_DROP_PREFIX/.
# Does not delete, move, or overwrite objects already in the bucket.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROFILE="${AWS_PROFILE:-stream-catalog-dev}"
REGION="${AWS_REGION:-us-east-1}"
BUCKET="${INGEST_S3_BUCKET:-}"
S3_PREFIX="${INGEST_S3_PREFIX:-deliveries}"
ASPERA_PREFIX="${ASPERA_DROP_PREFIX:-inbound}"
QUEUE_NAME="${INGESTION_QUEUE_NAME:-relay-inbound-ingestion}"
DLQ_NAME="${INGESTION_DLQ_NAME:-relay-inbound-ingestion-dlq}"
BACKEND_ENV="${ROOT}/backend/.env"

export AWS_PROFILE="$PROFILE"
export AWS_DEFAULT_REGION="$REGION"

aws_cli() {
  if command -v aws >/dev/null 2>&1; then
    aws "$@"
    return
  fi
  if [[ -x "$HOME/.local/bin/aws" ]]; then
    "$HOME/.local/bin/aws" "$@"
    return
  fi
  echo "AWS CLI not found. Install: uv tool install awscli" >&2
  exit 1
}

upsert_env() {
  local file="$1" key="$2" value="$3"
  local tmp
  tmp="$(mktemp)"
  if [[ -f "$file" ]] && grep -q "^${key}=" "$file"; then
    awk -v k="$key" -v v="$value" 'BEGIN { FS="="; OFS="=" } $1==k { print k, v; next } { print }' "$file" >"$tmp"
  else
    if [[ -f "$file" ]]; then
      cat "$file" >"$tmp"
    fi
    printf '%s=%s\n' "$key" "$value" >>"$tmp"
  fi
  mv "$tmp" "$file"
}

echo "==> Checking AWS credentials (profile: $PROFILE)"
if ! aws_cli sts get-caller-identity >/dev/null 2>&1; then
  echo "Not logged in. Run: aws sso login --profile $PROFILE" >&2
  exit 1
fi

ACCOUNT_ID="$(aws_cli sts get-caller-identity --query Account --output text)"
if [[ -z "$BUCKET" ]]; then
  BUCKET="stream-catalog-ingest-${ACCOUNT_ID}"
fi
INBOUND_PREFIX="${S3_PREFIX}/${ASPERA_PREFIX}/"
QUEUE_URL="$(aws_cli sqs create-queue --queue-name "$QUEUE_NAME" --query QueueUrl --output text)"
DLQ_URL="$(aws_cli sqs create-queue --queue-name "$DLQ_NAME" --query QueueUrl --output text)"
QUEUE_ARN="$(aws_cli sqs get-queue-attributes --queue-url "$QUEUE_URL" --attribute-names QueueArn --query Attributes.QueueArn --output text)"
DLQ_ARN="$(aws_cli sqs get-queue-attributes --queue-url "$DLQ_URL" --attribute-names QueueArn --query Attributes.QueueArn --output text)"

ATTR_FILE="$(mktemp)"
NOTIF_FILE="$(mktemp)"
trap 'rm -f "$ATTR_FILE" "$NOTIF_FILE" "$ERR_FILE"' EXIT

python3 - "$QUEUE_ARN" "$DLQ_ARN" "$BUCKET" "$ACCOUNT_ID" "$ATTR_FILE" <<'PY'
import json, sys
queue_arn, dlq_arn, bucket, account_id, path = sys.argv[1:]
policy = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "AllowS3InboundNotification",
            "Effect": "Allow",
            "Principal": {"Service": "s3.amazonaws.com"},
            "Action": "sqs:SendMessage",
            "Resource": queue_arn,
            "Condition": {
                "ArnLike": {"aws:SourceArn": f"arn:aws:s3:::{bucket}"},
                "StringEquals": {"aws:SourceAccount": account_id},
            },
        }
    ],
}
attributes = {
    "Policy": json.dumps(policy),
    "VisibilityTimeout": "120",
    "RedrivePolicy": json.dumps(
        {"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"}
    ),
}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(attributes, handle)
PY

aws_cli sqs set-queue-attributes --queue-url "$QUEUE_URL" --attributes "file://${ATTR_FILE}"

ERR_FILE="$(mktemp)"
EXISTING=""
set +e
EXISTING="$(aws_cli s3api get-bucket-notification-configuration --bucket "$BUCKET" --output json 2>"$ERR_FILE")"
READ_STATUS=$?
set -e
if [[ "$READ_STATUS" -ne 0 ]]; then
  echo "Could not read the bucket notification configuration. Not changing it." >&2
  cat "$ERR_FILE" >&2
  exit 1
fi
if [[ -z "${EXISTING//[[:space:]]/}" ]]; then
  EXISTING='{}'
fi
python3 - "$EXISTING" "$QUEUE_ARN" "$INBOUND_PREFIX" "$NOTIF_FILE" <<'PY'
import json, sys
raw, queue_arn, prefix, path = sys.argv[1:]
try:
    config = json.loads(raw) if raw.strip() else {}
except json.JSONDecodeError:
    raise SystemExit("Bucket notification configuration was not JSON. Not changing it.")
if not isinstance(config, dict):
    config = {}
queues = [item for item in config.get("QueueConfigurations", []) if isinstance(item, dict)]
queues = [item for item in queues if item.get("Id") != "relay-inbound-ingestion"]
queues.append(
    {
        "Id": "relay-inbound-ingestion",
        "QueueArn": queue_arn,
        "Events": ["s3:ObjectCreated:*"],
        "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": prefix}]}},
    }
)
config["QueueConfigurations"] = queues
with open(path, "w", encoding="utf-8") as handle:
    json.dump(config, handle)
PY

aws_cli s3api put-bucket-notification-configuration \
  --bucket "$BUCKET" \
  --notification-configuration "file://${NOTIF_FILE}"

if [[ -f "$BACKEND_ENV" ]]; then
  upsert_env "$BACKEND_ENV" "INGESTION_SQS_QUEUE_URL" "$QUEUE_URL"
fi

echo ""
echo "Inbound ingestion notifications are on."
echo "  Prefix: s3://${BUCKET}/${INBOUND_PREFIX}"
echo "  Queue:  ${QUEUE_URL}"
echo "  DLQ:    ${DLQ_URL}"
echo "Set INGESTION_SQS_QUEUE_URL on Render, then restart the API."
echo "The API identity also needs sqs:ReceiveMessage, sqs:DeleteMessage, and sqs:GetQueueAttributes on this queue."
echo "Source objects are left in place."
