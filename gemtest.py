from google import genai
import os

# Load GenAI API key from environment variable `GENAI_API_KEY`
api_key = os.getenv("GENAI_API_KEY")
print("GENAI_API_KEY present:", bool(api_key))
if api_key:
    try:
        masked = api_key[:4] + "..." + api_key[-4:]
    except Exception:
        masked = "<invalid>"
    print("GENAI_API_KEY (masked):", masked)
else:
    print("GENAI_API_KEY not set")
    raise SystemExit("Set GENAI_API_KEY and re-run")

client = genai.Client(api_key=api_key)

try:
    models = client.list_models()
except Exception:
    models = client.models.list()

for m in models:
    print(m)