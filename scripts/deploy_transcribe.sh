#!/usr/bin/env bash
#
# Deploy the speech-to-text service (Gemini Transcribe 1 on Vertex AI) to Cloud Run.
#
# Scales to zero (--min-instances 0) so idle cost is $0/mo; only pays PayGo ($0.0032/min) when
# the in-app mic button is used.
#
# Usage:
#   PROJECT_ID=your-gcp-project REGION=us-east4 ./scripts/deploy_transcribe.sh
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?set PROJECT_ID=your-gcp-project}"
REGION="${REGION:-us-east4}"
SERVICE="${SERVICE:-convo-live-transcribe}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# --clear-base-image: required when the source contains a Dockerfile (no managed base image).
CLOUDSDK_CORE_DISABLE_PROMPTS=1 gcloud run deploy "$SERVICE" \
  --project "$PROJECT_ID" --region "$REGION" \
  --source "$ROOT/functions/convo_live_transcribe" \
  --memory 512Mi --cpu 1 --min-instances 0 --max-instances 4 --timeout 120 \
  --clear-base-image \
  --allow-unauthenticated

echo
echo "URL: $(gcloud run services describe "$SERVICE" --project "$PROJECT_ID" --region "$REGION" \
          --format='value(status.url)')"
echo "Put that in frontend/src/services/firebase.config.ts -> appConfig.transcribeUrl"
