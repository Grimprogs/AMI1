from google import genai
from google.genai import types
import boto3
import os
import json
from pydub import AudioSegment
import time
import django


os.environ.setdefault("DJANGO_SETTINGS_MODULE", "zaudit_ai.settings")
django.setup()

from audits.models import AuditRecord, Transcription



# Support a single env var `ZA_AUDIT_CONFIG` that can be either:
# - a JSON string with keys (genai_api_key, aws_access_key_id, aws_secret_access_key, bucket, prefix)
# - a path to a JSON file containing the same keys
# If `ZA_AUDIT_CONFIG` is not provided, fall back to individual env vars.
config_raw = os.getenv("ZA_AUDIT_CONFIG")
config = {}

# If env var not set, try to find a ZA_AUDIT_CONFIG file in the script dir or cwd
if not config_raw:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(script_dir, "ZA_AUDIT_CONFIG"),
        os.path.join(os.getcwd(), "ZA_AUDIT_CONFIG"),
    ]
    for p in candidates:
        if os.path.exists(p):
            config_raw = p
            print(f"Found ZA_AUDIT_CONFIG file: {p}")
            break

if config_raw:
    # try file path first
    if os.path.exists(config_raw):
        try:
            with open(config_raw, "r", encoding="utf-8") as cf:
                config = json.load(cf)
        except Exception as e:
            print("Failed to read ZA_AUDIT_CONFIG file:", e)
            raise
    else:
        # try parsing JSON string
        try:
            config = json.loads(config_raw)
        except Exception:
            # support simple key=val;key=val pairs as fallback
            try:
                pairs = [p for p in config_raw.split(";") if p]
                for p in pairs:
                    k, v = p.split("=", 1)
                    config[k.strip()] = v.strip()
            except Exception:
                print("ZA_AUDIT_CONFIG not valid JSON or key=val pairs")

# Populate values from config or individual env vars
GENAI_API_KEY = config.get("genai_api_key") or config.get("GENAI_API_KEY") or os.getenv("GENAI_API_KEY")
if not GENAI_API_KEY:
    raise SystemExit("Set GENAI_API_KEY (or provide ZA_AUDIT_CONFIG) before running")
print("GENAI_API_KEY present:", bool(GENAI_API_KEY))
client = genai.Client(api_key=GENAI_API_KEY)

# AWS credentials: prefer config then env vars, otherwise default chain
AWS_ACCESS_KEY_ID = config.get("aws_access_key_id") or os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = config.get("aws_secret_access_key") or os.getenv("AWS_SECRET_ACCESS_KEY")
if AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY:
    s3 = boto3.client(
        "s3",
        aws_access_key_id=AWS_ACCESS_KEY_ID,
        aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
    )
else:
    s3 = boto3.client("s3")

BUCKET = config.get("bucket") or os.getenv("BUCKET") or "zaudit-audio-raw-prod-zayf"
PREFIX = config.get("prefix") or os.getenv("PREFIX") or "processed/"

# create folder
os.makedirs("temp_audio", exist_ok=True)

MODEL_NAME = "gemini-2.5-flash"  # choose a model that supports generateContent

# Prompt used for all transcriptions (keep consistent for chunked and full files)
PROMPT = """
You are an expert transcription system.

- Transcribe accurately
- Language may be Hinglish or Marathi
- Remove filler repetitions like "नाही नाही नाही"
- Keep meaning intact
- Return clean readable text only
"""

# Use paginator to list all objects (handles >1000 objects)
paginator = s3.get_paginator("list_objects_v2")

def split_audio(file_path, chunk_ms=30000):
    audio = AudioSegment.from_wav(file_path)
    chunks = []

    base = os.path.splitext(os.path.basename(file_path))[0]
    for i in range(0, len(audio), chunk_ms):
        chunk = audio[i:i+chunk_ms]
        chunk_name = f"temp_audio/{base}_chunk_{i}.wav"
        chunk.export(chunk_name, format="wav")
        chunks.append(chunk_name)

    return chunks


for page in paginator.paginate(Bucket=BUCKET, Prefix=PREFIX):
    for obj in page.get("Contents", []):
        key = obj["Key"]

        if key.endswith("/") or not key.endswith(".wav"):
            continue

        filename = key.split("/")[-1]
        local_path = f"temp_audio/{filename}"

        print(f"\n🔄 Processing: {filename}")

        try:
            s3.download_file(BUCKET, key, local_path)

            size = os.path.getsize(local_path)

            if size > 20 * 1024 * 1024:
                print(f"⚠️ Large file → chunking")

                chunk_files = split_audio(local_path)
                full_text = ""

                for chunk_path in chunk_files:
                    with open(chunk_path, "rb") as f:
                        audio_bytes = f.read()
                    
                    response = None
                    for attempt in range(3):
                        try:
                            response = client.models.generate_content(
                                model=MODEL_NAME,
                                contents=[
                                    types.Part.from_text(text=PROMPT),
                                    types.Part.from_bytes(
                                        data=audio_bytes,
                                        mime_type="audio/wav"
                                    ),
                                ],
                            )
                            break
                        except Exception as e:
                            print(f"Retry {attempt+1}: {e}")
                            time.sleep(2)

                    if response is None:
                        print(f"❌ Failed after retries for chunk {chunk_path}")
                        if os.path.exists(chunk_path):
                            try:
                                os.remove(chunk_path)
                            except Exception:
                                pass
                        continue

                    full_text += getattr(response, "text", "") + " "

                    if os.path.exists(chunk_path):
                        try:
                            os.remove(chunk_path)
                        except Exception:
                            pass

                final_text = full_text.strip()
                s3_url = f"https://{BUCKET}.s3.amazonaws.com/{key}"

                audit, created = AuditRecord.objects.get_or_create(
                    audio_s3_url=s3_url
                )

                if not Transcription.objects.filter(audit=audit, engine="gemini").exists():
                    Transcription.objects.create(
                        audit=audit,
                        engine="gemini",
                        transcript=final_text,
                    )

            else:
                with open(local_path, "rb") as f:
                    audio_bytes = f.read()

                response = None
                for attempt in range(3):
                    try:
                        response = client.models.generate_content(
                            model=MODEL_NAME,
                            contents=[
                                types.Part.from_text(text=PROMPT),
                                types.Part.from_bytes(
                                    data=audio_bytes,
                                    mime_type="audio/wav"
                                ),
                            ],
                        )
                        break
                    except Exception as e:
                        print(f"Retry {attempt+1}: {e}")
                        time.sleep(2)

                if response is None:
                    print(f"❌ Failed after retries for {filename}")
                    if os.path.exists(local_path):
                        try:
                            os.remove(local_path)
                        except Exception:
                            pass
                    continue

                final_text = getattr(response, "text", "")

                s3_url = f"https://{BUCKET}.s3.amazonaws.com/{key}"

                audit, created = AuditRecord.objects.get_or_create(
                    audio_s3_url=s3_url
                )

                if not Transcription.objects.filter(audit=audit, engine="gemini").exists():
                    Transcription.objects.create(
                        audit=audit,
                        engine="gemini",
                        transcript=final_text,
                    )


            out_path = f"temp_audio/{os.path.splitext(filename)[0]}.txt"

            with open(out_path, "w", encoding="utf-8") as f:
                f.write(final_text)

            print(f"✅ Saved: {out_path}")

            if os.path.exists(local_path):
                try:
                    os.remove(local_path)
                except Exception:
                    pass

        except Exception as e:
            print(f"❌ Error: {e}")