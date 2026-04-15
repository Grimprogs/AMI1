import boto3
import os
import json
from urllib.parse import urlparse
from django.shortcuts import render, get_object_or_404
from botocore.config import Config
from .models import AuditRecord, Transcription

# Load AWS credentials from ZA_AUDIT_CONFIG file (in repo or cwd) or env vars
config_raw = os.getenv("ZA_AUDIT_CONFIG")
config = {}
if not config_raw:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(script_dir, "ZA_AUDIT_CONFIG"),
        os.path.join(os.getcwd(), "ZA_AUDIT_CONFIG"),
    ]
    for p in candidates:
        if os.path.exists(p):
            config_raw = p
            break

if config_raw:
    try:
        if os.path.exists(config_raw):
            with open(config_raw, "r", encoding="utf-8") as cf:
                config = json.load(cf)
        else:
            config = json.loads(config_raw)
    except Exception as e:
        print("Failed to parse ZA_AUDIT_CONFIG:", e)

# prefer config values then env vars
AWS_ACCESS_KEY_ID = config.get("aws_access_key_id") or os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = config.get("aws_secret_access_key") or os.getenv("AWS_SECRET_ACCESS_KEY")
CONFIG_REGION = config.get("region") or os.getenv("AWS_REGION")

# bucket name
BUCKET = config.get("bucket") or os.getenv("BUCKET") or "zaudit-audio-raw-prod-zayf"

# create a basic client to probe bucket location (if credentials provided)
try:
    if AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY:
        s3_probe = boto3.client(
            "s3",
            aws_access_key_id=AWS_ACCESS_KEY_ID,
            aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
        )
    else:
        s3_probe = boto3.client("s3")

    # try to discover bucket region
    try:
        loc = s3_probe.get_bucket_location(Bucket=BUCKET)
        bucket_region = loc.get("LocationConstraint") or "us-east-1"
    except Exception:
        bucket_region = CONFIG_REGION or None

except Exception:
    s3_probe = None
    bucket_region = CONFIG_REGION or None

# now recreate S3 client with SigV4 and explicit region when possible
botocore_conf = Config(signature_version="s3v4")
if AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY:
    if bucket_region:
        s3 = boto3.client(
            "s3",
            aws_access_key_id=AWS_ACCESS_KEY_ID,
            aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
            region_name=bucket_region,
            config=botocore_conf,
        )
    else:
        s3 = boto3.client(
            "s3",
            aws_access_key_id=AWS_ACCESS_KEY_ID,
            aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
            config=botocore_conf,
        )
else:
    if bucket_region:
        s3 = boto3.client("s3", region_name=bucket_region, config=botocore_conf)
    else:
        s3 = boto3.client("s3", config=botocore_conf)

def audit_detail(request, audit_id):
    audit = get_object_or_404(AuditRecord, id=audit_id)
    # parse stored audio URL/key robustly
    s3_url = audit.audio_s3_url or ""
    audio_url = s3_url
    # prepare debug fields
    bucket_to_use = BUCKET
    key = ""
    resolved = False
    try:
        parsed = urlparse(s3_url)

        if parsed.scheme == "s3":
            bucket_to_use = parsed.netloc
            key = parsed.path.lstrip("/")
        elif parsed.scheme in ("http", "https"):
            host = parsed.netloc
            path = parsed.path.lstrip("/")
            # host like 'bucket.s3.amazonaws.com' -> extract bucket
            if host.endswith(".s3.amazonaws.com"):
                bucket_to_use = host.split(".")[0]
                key = path
            else:
                # host may be s3.region.amazonaws.com with path /bucket/key
                key = path
        else:
            # not a URL; treat as key
            key = s3_url.lstrip("/")

        if key:
            try:
                # verify object exists (helps diagnose permissions/keys)
                head = s3.head_object(Bucket=bucket_to_use, Key=key)
                content_type = head.get("ContentType", "application/octet-stream")
                # generate presigned URL and force response content-type to the stored content type
                audio_url = s3.generate_presigned_url(
                    "get_object",
                    Params={
                        "Bucket": bucket_to_use,
                        "Key": key,
                        "ResponseContentType": content_type,
                    },
                    ExpiresIn=3600,
                )
                resolved = True
            except Exception as e:
                print(f"S3 access/generate_presigned_url failed: {e}")
                # fallback to stored URL
                audio_url = s3_url
                content_type = None
    except Exception as e:
        print(f"Failed to parse audio_s3_url: {e}")
        audio_url = s3_url

    gemini = Transcription.objects.filter(audit=audit, engine="gemini").first()

    return render(
        request,
        "audits/detail.html",
        {
            "audit": audit,
            "gemini": gemini,
            "audio_url": audio_url,
            "raw_s3_url": s3_url,
            "resolved_bucket": bucket_to_use,
            "resolved_key": key,
            "s3_resolved": resolved,
            "resolved_content_type": content_type,
        },
    )


def audit_list(request):
    audits = AuditRecord.objects.order_by("-created_at")
    return render(request, "audits/list.html", {"audits": audits})