# Albacete MedDev Wound Scan PoC - Technical Documentation

> **Last updated:** 2026-12-14 · **Environment:** `poc` · **AWS account:** `962524581373` · **Region:** `us-east-1`
>
> This document describes the solution **as implemented in this repository** (`PoC-woundscan/`): an iOS LiDAR capture app, a serverless AWS backend (CDK, Python 3.13) and a measurement pipeline that turns a LiDAR capture (a sideways sweep of up to 12 frames, or a 5-frame burst) into wound measurements, two diagrams and a plain-language summary.
> Resource names, limits and thresholds below are taken from the source code and CDK configuration (`IaC/lib/config/poc.ts`). 

## Table of Contents

1. [Solution Architecture](#solution-architecture)
2. [Component Descriptions](#component-descriptions)
3. [Measurement Pipeline](#measurement-pipeline)
4. [Narration and Guardrail Pipeline](#narration-and-guardrail-pipeline)
5. [Data Flows](#data-flows)
6. [API Reference](#api-reference)
7. [Data Model](#data-model)
8. [Configuration](#configuration)
9. [Architectural Decisions](#architectural-decisions)
10. [CDK & Source Code Structure](#cdk--source-code-structure)
11. [DevOps: AWS Access, Deployment & Maintenance](#devops-aws-access-deployment--maintenance)
12. [Post-Deployment: Validation with Synthetic Scans](#post-deployment-validation-with-synthetic-scans)
13. [Known Limitations](#known-limitations)

---

## Solution Architecture

![Solution Architecture](Albacete%20MedDev.jpeg)

*Figure 1 - Solution architecture (`Docs/Albacete MedDev.jpeg`). The figure omits the Bedrock Guardrail, the SQS dead-letter queue and the separate Step Functions state bucket, which are described below and shown in Figure 2.*

```mermaid
flowchart LR
    subgraph Client["Client"]
        IOS["iOS app<br/>SwiftUI + ARKit LiDAR"]
    end

    APIGW["API Gateway<br/>HTTP API (no authorizer)"]
    API["ApiHandlerLambda"]
    DDB[("DynamoDB<br/>session-schema")]
    S3A[("S3 assets bucket<br/>scans/ and processed/")]
    S3S[("S3 state bucket<br/>work/")]
    SQS[["SQS assets queue<br/>+ DLQ (3 receives)"]]
    UC["UploadCoordinatorLambda"]

    subgraph SFN["Step Functions: wound-scan-poc-workflow"]
        direction TB
        P["PREPROCESS"] --> S["SEGMENT"] --> C["COMPUTE"] --> D["GENERATE_DIAGRAMS"] --> N["NARRATE"]
    end

    SM["SageMaker Serverless endpoint<br/>SAM ViT-B (CPU)"]
    BR["Amazon Bedrock<br/>gpt-oss-120b / Llama 3.3 70B"]
    GR["Bedrock Guardrail v2"]

    IOS -- "1. POST /scans" --> APIGW --> API
    API -- "scan record: UPLOADING" --> DDB
    API -- "scanId + 5 x frameCount presigned PUT URLs" --> IOS
    IOS -- "2. PUT 5 files per frame" --> S3A
    S3A -- "ObjectCreated (scans/)" --> SQS --> UC
    UC -- "all files present? PROCESSING" --> DDB
    UC -- "StartExecution" --> SFN
    SFN -. "status, errors" .-> DDB
    P & S & C & D & N <-->|"I/O"| S3A
    P & S & C & D & N <-->|"intermediates"| S3S
    S -- "InvokeEndpoint (RGB + point)" --> SM
    N -- "Converse" --> BR
    N -- "ApplyGuardrail (OUTPUT)" --> GR
    IOS -- "3. GET /scans/{id}/status (poll)" --> APIGW
    IOS -- "4. GET /scans/{id}/results" --> APIGW
    API -- "reads results, presigned GET" --> S3A
```

*Figure 2 - Component and data-flow view generated from the CDK code.*

**Cross-cutting services**

| Concern | Implementation |
|---------|----------------|
| Encryption at rest | Three customer-managed, multi-region KMS keys: assets bucket, Step Functions state bucket, DynamoDB table |
| Logging | One CloudWatch log group per Lambda (`/aws/lambda/<name>`, 1-month retention) and one for the state machine (`/aws/states/wound-scan-poc-workflow`, log level `ALL`, execution data included) |
| Tagging | Every stack is tagged `Workspace`, `Env` (`poc`) and `CDK=true` |
| Infrastructure as code | AWS CDK v2 (TypeScript), six stacks, deployed with `-c environment=poc` |

---

## Component Descriptions

### Mobile Client (iOS)

| Component | Technology | Purpose |
|-----------|------------|---------|
| App | SwiftUI, iOS 16.0+, iPhone only, portrait only, display name `WoundScan-PoC`, bundle id `com.albacete.woundscan`, version 1.0 build 11 | Full-screen camera capture view with a centre reticle; results are presented as a full-screen cover with a close button |
| LiDAR capture | ARKit `ARWorldTrackingConfiguration` with `.sceneDepth` and `.smoothedSceneDepth` | Captures RGB, depth map, confidence map, intrinsics and the ARKit camera pose of every frame. Prefers the 1920-px-wide video format. `AppConstants.Capture.mode` selects `sweep` (the current setting) or `burst` |
| Capture guidance | `CaptureGuidance`, `GuidanceEstimator`, `AppConstants.Guidance` | Live checks at 10 Hz: distance, tilt, steadiness, tracking state and ambient light. The Scan button is disabled unless depth is available, tracking is normal and the distance is 25-40 cm (`Guidance.enforce = true`); tilt (over 20 degrees from straight down), motion and low light (below 300 lm) only warn |
| Operator label | `CaptureViewModel.label` | Optional free-text label (for example `W5 25cm matte`) stored in the session and in every frame's metadata; cleared after each scan |
| Device requirement | `UIRequiredDeviceCapabilities`: `arkit` only (`lidar-depth-sensor` was removed for App Store policy); `LSRequiresIPhoneOS`; `SUPPORTS_XR_DESIGNED_FOR_IPHONE_IPAD = NO` | LiDAR is checked at runtime (`supportsFrameSemantics(.sceneDepth)`); without it the app shows an error ("iPhone 12 Pro or later") |
| Networking | `ScanAPIClient` (`URLSession`, 120 s request / 300 s resource timeout) | Calls the three API routes and PUTs files to presigned URLs, up to 6 uploads in parallel. ATS exception for `amazonaws.com` only. Decodes `error` and `failedStep` from `/status` and shows the server's reason when a scan fails |
| Results | `ResultsView` | Shows six measurement cards (length, width, bed area, depth, peri-wound area and, when the scan has one, an estimated volume shown as "≈ x.xx ml" with a warning "Low confidence – likely underestimated" when `volume_estimate.confidence` is `low`), the SVG top view (rendered in a `WKWebView` and scaled to fit), the PNG cross-section, the narration and a "not a clinical assessment" disclaimer. The header shows a local scan counter (`Scan #N`, kept in `UserDefaults`). On failure it shows the error and a "Go Back" button |
| Polling | `AppConstants.Polling` | Polls `/status` every 3 s, up to 60 attempts (3 minutes, sized to cover the SageMaker cold start) |

The app has two capture modes, selected at build time by `AppConstants.Capture.mode` (currently **`sweep`**). Each frame is 5 files (see [Data Model](#data-model) for formats). RGB is JPEG, depth is the raw ARKit float32 buffer and confidence is the raw uint8 buffer.

| Mode | How it works | Frames / files |
|------|--------------|----------------|
| `sweep` (current) | After tapping Scan, the user slides the phone about 8 cm sideways while keeping the wound in the circle. A frame is taken every 0.3 s until the camera has travelled 8 cm, 12 frames are taken, or 8 s pass. A progress bar shows the travel, turns red and asks the user to slow down above 0.10 m/s. If the camera moved less than 4 cm the capture fails with a message asking to repeat it. JPEG quality 0.85; the raw per-frame depth (`sceneDepth`) is preferred because smoothed depth blends frames taken from different positions | Up to 12 frames, so up to 60 files; `session.frameCount` announces the real count |
| `burst` | The original capture: 5 frames 0.5 s apart while the phone is held still. JPEG quality 0.92; temporally smoothed depth (`smoothedSceneDepth`) is preferred | 5 frames, 25 files |

Every frame's `metadata.json` carries the ARKit `cameraTransform` (16 floats, column-major), which the backend uses for multi-view depth refinement, plus QA fields: capture mode, label, device model, iOS version, app version and build, depth source and size, centre distance, tilt, speed, tracking state, ambient light, exposure and the guidance issues present at capture. The backend ignores keys it does not use.

> **Sweep length history.** Earlier builds of the app captured up to **30 frames** at 0.12 s intervals. From build 11 the sweep takes up to 12 frames at 0.3 s intervals, which spans the same ~3.6 s and cuts the upload about 2.5x; the backend uses at most 9 frames for stereo. Scans captured with earlier builds therefore contain up to 150 files; `session.appBuild` (and each frame's metadata) identifies the build that took them.

### API Layer

| Component | Technology | Purpose |
|-----------|------------|---------|
| API Gateway | HTTP API (API Gateway v2), name `wound-scan-poc-scans-gateway`, default stage | Three routes, all integrated with `ApiHandlerLambda` |
| CORS | `allowOrigins: *`, `allowMethods: ANY`, `allowHeaders: authorization, content-type` | Open CORS |
| Authentication | **None** - no authorizer is configured | See [Known Limitations](#known-limitations) |

Base URL: `https://7vo1pzlg1f.execute-api.us-east-1.amazonaws.com`. The URL is not exported as a CloudFormation output; see [Finding the API URL](#finding-the-api-url).

**Route table** (from `IaC/lib/stacks/compute-stack.ts`)

| Method | Path | Lambda | Purpose |
|--------|------|--------|---------|
| POST | `/scans` | `ApiHandlerLambda` | Create a scan record and return 5 presigned upload URLs per frame (25 for a 5-frame burst, 60 for the app's 12-frame sweep) |
| GET | `/scans/{scanId}/status` | `ApiHandlerLambda` | Return the scan status (with the failure reason and failed step when `FAILED`) |
| GET | `/scans/{scanId}/results` | `ApiHandlerLambda` | Return measurements, diagram URLs and narration (status `COMPLETE` only) |

Full request/response contracts are in the [API Reference](#api-reference).

### Compute (Lambda Functions)

All functions use Python 3.13 on x86_64, `index.handler` as entry point, and a dedicated IAM role and log group each.

| Function (deployed name) | Timeout | Memory | Trigger | Purpose |
|--------------------------|---------|--------|---------|---------|
| ApiHandlerLambda (`apihandlerlambda-poc`) | 30 s | 256 MB | API Gateway | Creates scans, presigned URLs, status and results |
| UploadCoordinatorLambda (`uploadcoordinatorlambda-poc`) | 30 s | 256 MB | SQS (batch size 10) | Counts uploaded frame files; starts the workflow when all expected files (5 x `session.frameCount`) are present |
| PreProcessLambda (`preprocesslambda-poc`) | 180 s | 3008 MB | Step Functions | Parallel frame fetch, sharpness scoring, best-frame selection, depth cleanup and registration, camera-pose collection |
| SegmentLambda (`segmentlambda-poc`) | 180 s | 2048 MB | Step Functions | Wound locator, two-pass SAM segmentation via SageMaker, quality gates, depth fallback, peri-wound ring |
| ComputeLambda (`computelambda-poc`) | 300 s | 4096 MB | Step Functions | Optional multi-view depth refinement, reference-plane fit, measurements, volume estimate |
| GenerateDiagramsLambda (`generatediagramslambda-poc`) | 60 s | 1024 MB | Step Functions | Top-view SVG and cross-section PNG |
| NarrateLambda (`narratelambda-poc`) | 180 s | 512 MB | Step Functions | Bedrock narration with local checks and guardrail |

The five pipeline handlers are one-line wrappers; all logic lives in the shared `woundlib` package (`Backend/lambdas/step_functions/shared/woundlib/`).

**Lambda layer**

| Layer | Contents | Attached to |
|-------|----------|-------------|
| `wound-scan-poc-pipeline-deps` | `numpy==2.5.4`, `pillow==12.3.0`, and the `woundlib` package | The five pipeline Lambdas |

The layer is bundled by CDK at synth time: first locally with `pip install --only-binary` for `manylinux_2_28_x86_64` / `python 3.13` (no Docker needed), and falling back to Docker (`lambda.Runtime.PYTHON_3_13.bundlingImage`) if the local install fails.

**Environment variables**

| Function | Variables |
|----------|-----------|
| PreProcess, Compute, GenerateDiagrams | `STATE_BUCKET` |
| Segment | `STATE_BUCKET`, `SAGEMAKER_ENDPOINT_NAME`, `SAGEMAKER_ENDPOINT_ARN` |
| Narrate | `STATE_BUCKET`, `BEDROCK_GUARDRAIL_ID`, `BEDROCK_GUARDRAIL_VERSION`, `NARRATE_MODEL_IDS` |
| ApiHandler, UploadCoordinator | none - table, bucket and state machine ARN are constants in the source (see [Known Limitations](#known-limitations)) |

**IAM summary** (one role per function, `lambda.amazonaws.com` trust)

| Function | Permissions beyond CloudWatch Logs |
|----------|------------------------------------|
| ApiHandler | S3 read/write on assets bucket + KMS; DynamoDB read/write + KMS decrypt; `states:StartExecution`/`DescribeExecution` on the state machine |
| UploadCoordinator | S3 read (`ListBucket`) on assets bucket + KMS decrypt; DynamoDB read/write; `states:StartExecution`/`DescribeExecution`; SQS consume |
| PreProcess, Compute, GenerateDiagrams | S3 read/write on both buckets + KMS; DynamoDB read/write |
| Segment | As above, plus `sagemaker:InvokeEndpoint` on the SAM endpoint ARN |
| Narrate | As above, plus `bedrock:InvokeModel` and `bedrock:ApplyGuardrail` on `*` |

### Data Storage

| Component | Technology | Purpose |
|-----------|------------|---------|
| S3 assets bucket | `wound-scan-poc-assets-962524581373-us-east-1-an`; versioned; SSE-KMS; account-regional namespace | Uploaded frames (`scans/`) and published results (`processed/`). CORS rule allows `PUT` from any origin (presigned uploads) |
| S3 state bucket | `wound-scan-poc-sf-state-<account>-us-east-1-an`; versioned; SSE-KMS | Pipeline intermediates (`work/`). No CORS rule (not presigned) |
| DynamoDB | `wound-scan-poc-session-schema`; on-demand; partition key `id` (string); no sort key; CMK; Contributor Insights on | One item per scan: status, session payload, execution metadata, errors |

Both buckets and the log groups use `RemovalPolicy.DESTROY`; the buckets also set `autoDeleteObjects`.

### AI/ML

| Component | Model / Service | Purpose |
|-----------|-----------------|---------|
| Wound segmentation | SAM ViT-B (`facebook/sam-vit-base`, Apache-2.0) on a **SageMaker Serverless Inference** endpoint (CPU, 6144 MB, max concurrency 2) | Promptable segmentation: one positive point (image centre, or the located wound) plus optional negative points on the surrounding surface |
| Endpoint container | `huggingface-pytorch-inference:2.6.0-transformers4.51.3-cpu-py312-ubuntu22.04` (ECR `763104351884`, us-east-1) | Custom handler `Backend/sagemaker/sam/code/inference.py` |
| Narration | Bedrock `openai.gpt-oss-120b-1:0`, then `us.meta.llama3-3-70b-instruct-v1:0` (tried in that order) | Plain-language paragraph of the measured values |
| Output safety | Bedrock Guardrail `wound-scan-poc-narrate-guardrail`, version 2 (STANDARD tier, cross-region profile `us.guardrail.v1:0`) | Blocks diagnosis, staging, treatment and prognosis language |

**SAM endpoint contract** (`inference.py`)

```json
// Request (application/json)
{ "image": "<base64 JPEG/PNG>", "points": [[x, y], [x2, y2]], "labels": [1, 0], "multimask_output": true }
// labels: 1 = positive point (on the wound), 0 = negative point (on the surrounding surface)

// Response (application/json)
{ "masks": ["<base64 PNG, 0/255, same size as input>", "..."], "scores": [0.97, 0.91, 0.88],
  "size": [w, h], "seconds": 4.2,
  "cached": false, "encodeSeconds": 3.9, "decodeSeconds": 0.3, "threads": 4 }
```

**Image-embedding cache and thread sizing.** The ViT-B image encoder accounts for about 97 % of the cost of a call, and SEGMENT prompts SAM twice on the same image (centre prompt, then the located prompt with negative points). The handler therefore caches the image embedding in process memory, keyed by the SHA-1 of the image bytes (4 entries, least recently used evicted first). A repeat call on the same image runs only the prompt encoder and mask decoder and returns `cached: true`; masks and scores are identical to an uncached call. The endpoint runs one model-server worker, so consecutive calls that reach the same warm container share the cache, while a call routed to another container simply recomputes (same result, slower). `encodeSeconds` and `decodeSeconds` split the call time, and `threads` reports the PyTorch thread count. That count comes from the container's CPU quota (cgroup v2 `cpu.max`, then cgroup v1, then the CPU affinity) instead of the host core count, which oversubscribed threads on a quota-limited serverless container; set the environment variable `SAM_THREADS` to override it. The commit that introduced this reports, for the deployed endpoint, a second call on the same image dropping from about 14 s to 0.5 s, the encoder from 14 s to 10.4 s, and the SEGMENT step from about 22 s to 12.6 s; these figures were not re-measured for this document.

The Hugging Face inference toolkit JSON-encodes the `(body, content_type)` tuple returned by `transform_fn` as a two-item list; `segmentation._unwrap` accepts that form, a JSON string, or a plain dict.

The model artifact (`Backend/sagemaker/sam/build/model.tar.gz`, ~375 MB) is **not in the repository** (it is too large and `build/` is git-ignored; see [Build the SAM model artifact](#build-the-sam-model-artifact-required-before-any-cdk-command)): `build_model.py` downloads `config.json`, `preprocessor_config.json` and `model.safetensors` from Hugging Face and packs them with `code/inference.py`. CDK uploads the tarball as an asset.

### Event-Driven Components

| Component | Purpose |
|-----------|---------|
| S3 event notification | `ObjectCreated` on the assets bucket, filtered to prefix `scans/`, so pipeline outputs under `processed/` never trigger anything |
| SQS `wound-scan-poc-assets-sqs` | Buffers S3 events for `UploadCoordinatorLambda` (visibility timeout 180 s) |
| SQS `wound-scan-poc-assets-sqs-dlq` | Receives messages after 3 failed receives |
| Step Functions `wound-scan-poc-workflow` | Standard workflow, 900 s timeout, orchestrates the five pipeline steps and records status in DynamoDB |

---

## Measurement Pipeline

The state machine runs five Lambda steps in sequence. **Steps exchange data only through S3**; Step Functions carries just small JSON summaries under `$.steps.<step>`.

```
Input: { scanId, bucket, prefix, session }

MarkProcessing (DynamoDB) -> PREPROCESS -> SEGMENT -> COMPUTE -> GENERATE_DIAGRAMS -> NARRATE -> MarkComplete (DynamoDB)
                                 |            |          |              |                |
                                 +------------+----------+--------------+----------------+--> tag failed step -> MarkFailed -> Fail
```

Each step receives `{ scanId, bucket, prefix, session, retryCount }`.

### Retry policy

| Step | Retries (`maxAttempts`) | Initial interval | Notes |
|------|------------------------|------------------|-------|
| PREPROCESS | 1 | 3 s | |
| SEGMENT | 2 | 15 s | Patient retries: SageMaker Serverless cold start takes 30-90 s. On the last attempt (`retryCount = 2`) the Lambda falls back to depth segmentation |
| COMPUTE | 1 | 3 s | |
| GENERATE_DIAGRAMS | 1 | 3 s | |
| NARRATE | 2 | 5 s | |

Backoff rate is 2 for all steps. `PipelineError` (a deterministic, user-meaningful failure) is **never retried** (`maxAttempts: 0`). Lambda service exceptions get the CDK default retry (`retryOnServiceExceptions`). After retries are exhausted, a `Pass` state records `failedStep`, then `MarkFailed` stores the message in DynamoDB and the execution ends in `Fail` (`ScanProcessingFailed`).

### Step 1 - PREPROCESS

1. Reads the frame count from `session.frameCount` (5 for a burst, up to 40 for a sweep; the state machine passes `session` to every step) and fetches all files of every frame **in parallel** (8 threads). Missing or unreadable frames are recorded and skipped. Fails with `No readable RGB frames in the capture bundle` if none are usable.
2. Scores sharpness as the variance of the Laplacian over the central 60 % of the image, computed on a half-size JPEG draft decode (about 4x faster); only the chosen frame is fully decoded.
3. Decodes depth/confidence (grid size inferred from the byte count and RGB aspect ratio: 256x192 or 256x144) and measures the **valid-depth fraction in the centre** (central half in each axis, 0.05-3.0 m).
4. Candidate frames need a centre valid fraction of at least 0.3. Fails with `No frame has usable LiDAR depth in the centre of the image` otherwise.
5. Best frame = highest `0.7 x (sharpness / max sharpness) + 0.3 x centre valid fraction`.
6. On the best frame: keeps only confident samples (`confidence >= 1`) when that retains more than half of the valid samples; 3x3 median that ignores invalid samples; diffusion in-painting of holes (96 iterations).
7. Resamples depth onto the **analysis grid** (RGB scaled to a 1024-px long side), scales the intrinsics, and writes `best_rgb.jpg` (JPEG quality 92), `preprocess.npz` and `preprocess.json` to the state bucket.
8. `preprocess.json` also records `frameCount`, `captureMode` (from the frame metadata, else `sweep` when more than 5 frames, otherwise `burst`), the RGB intrinsics and the ARKit `cameraTransform` (16 floats) of **every usable frame**, which COMPUTE uses for multi-view depth.

### Step 2 - SEGMENT

SEGMENT is a two-pass process: SAM proposes masks, a **wound locator** finds where the wound is, and the final mask is chosen by agreement between the two. A centre-point prompt alone fails when the wound is not exactly centred, because SAM's most confident mask is then the whole plate, limb or table.

1. **First SAM pass.** Prompt = the image centre (`w/2, h/2`), one positive point, `multimask_output: true` (read timeout 120 s, one SDK attempt; retries are left to Step Functions).
2. **Locate the container.** From SAM's first-pass masks (and the holes in its background masks, all at 1/4 resolution) the locator picks the *container*: the plate or skin region the wound sits on. It must cover 2 %-60 % of the frame, have solidity of at least 0.85 and an aspect ratio of at most 2.5, and not touch the image border.
3. **Locate the wound on the container.** Inside the container (eroded to stay off its rim) it builds a saliency map from the colour difference against the surface median (specular glare is suppressed) plus LiDAR relief against a robust quadratic surface fit, weighted toward the container centre. Fragments within 3 locator pixels are merged. A candidate region must cover 0.4 %-60 % of the container, have an aspect ratio of at most 3.5 (rejects scale bars, text and plate edges) and a mean colour difference of at least 0.30 (rejects relief-only blobs such as engraved marks or LiDAR noise).
4. **Second SAM pass** (when a region was located). The prompt moves to a point deep inside the located region, with up to four negative points on the container away from it. The endpoint reuses the cached embedding of the same image (see [SAM endpoint contract](#component-descriptions)), so this pass is much cheaper than the first. The final mask is the SAM mask (from both passes) with the best overlap with the located region (`method = sam_vit_b_located`). Masks are rejected if they are most of the container (over 60 %), touch the border, or spill off the container. A mask is accepted if its IoU with the region is at least 0.20, or if it holds at least 70 % of the region without growing beyond 6x its area. When the best-IoU mask covers under 90 % of the region, a fuller mask (at least 95 % cover, at most 3x the area, SAM score not lower) is preferred. Finally, if a mask that contains the pick (at least 95 %), is at least 10 % larger, is at most 3x the seed area and has a SAM score at least 0.05 higher exists, it replaces the pick; this captures a differently coloured part of the wound, such as slough beside granulation, that the seed missed. A "rim rule" that would report only the wound bed inside a coloured peri-wound rim is implemented but **disabled** (`RIM_RULE_ENABLED = False`) until the definition is confirmed with the client.
5. **No agreeing mask.** If a region was located but no SAM mask matches it, the step fails with `Could not confirm the wound outline: segmentation and the wound locator disagree`, instead of reporting numbers the model does not confirm.
6. **No region located.** If the container was found but no wound on it, SAM is prompted again at the container centre (not the image centre, which may sit on a scale bar). The mask is then chosen as before: it contains the prompt, covers 0.05 %-50 % of the frame and touches the border on under 5 % of its perimeter, ranked by SAM score (`method = sam_vit_b`).
7. **Clean-up and fallback.** Open/close, the component at the prompt, and hole filling are applied. If the endpoint raises an error and `retryCount < 2`, the error is re-raised so Step Functions retries. On the last attempt, or if SAM returned no plausible mask, or the endpoint is not configured, the **depth fallback** runs: fit a plane to an annulus around the centre (0.15-0.40 of the image size; RMSE at most 1.5 mm), take pixels recessed more than 1.2 mm, accept only if the region is 0.05 %-12 % of the frame (`method = depth_fallback`).
8. **Quality gates.** The final mask is rejected with a `PipelineError` if it:
   - covers less than 0.05 % or more than 50 % of the frame;
   - touches the image edge (more than 0.5 % of its perimeter), so it is not an isolated wound;
   - covers more than 60 % of the located container (the wound could not be separated from the surface);
   - has solidity below 0.60 (too ragged to be a wound outline).

   Each message ends with *"Centre the wound in the frame and rescan."* and is shown to the person holding the phone.
9. Computes the **peri-wound ring**: pixels outside the wound within 20 mm (3D distance) of its boundary.
10. Writes `segment.npz`, `mask.png`, `ring.png`, `overlay.jpg` and `segment.json` (which also records the locator details: container and region fractions, prompt, negatives, IoU) to the state bucket.

### Step 3 - COMPUTE

1. **Multi-view refinement (sweep captures only).** If the capture has camera poses for the reference frame and at least two other frames, the reference depth map is refined with plane-sweep stereo (see [Multi-view depth refinement](#multi-view-depth-refinement)). It is skipped for burst captures, can be disabled with the Lambda environment variable `MULTIVIEW_DEPTH=0`, and **never fails a scan**: on any error the LiDAR depth is kept and the reason is recorded.
2. Back-projects the (possibly refined) depth to camera-space points (mm).
3. Fits the **reference plane** to the peri-wound ring (RANSAC, 300 iterations, 1.5 mm inlier threshold, followed by SVD refinement on the inliers); if the ring has fewer than 50 valid points, a wider 40-px annulus is used. The plane normal is oriented toward the camera.
4. Measurements:

| Output | Definition |
|--------|-----------|
| `length_mm` | Maximum Feret diameter of the wound outline, projected onto the reference plane by ray/plane intersection |
| `width_mm` | Extent of the outline perpendicular to the length axis |
| `bed_area_cm2` | Sum of pixel footprints on the reference plane inside the wound mask |
| `depth_mm` | 99th percentile of the recess (distance below the reference plane) of valid wound pixels |
| `peri_wound_area_cm2` | Sum of pixel footprints on the plane inside the 20 mm ring |
| `volume_ml` | Volume below the reference plane: for each valid wound pixel, recess (negative height only) x its footprint area on the plane, summed as an area-weighted mean recess times the bed area, so pixels without depth take the mean recess. Always an **estimate** |

5. Rounding: millimetres to 1 decimal, square centimetres and millilitres to 2 decimals. Fails with a `PipelineError` if length, width, bed area or peri-wound area is not greater than zero, or if the measured length exceeds **150 mm** (treated as the segmentation having picked the background).
6. **Stereo safety check.** If stereo was used and the measured depth exceeds **0.8 x the wound width**, the refinement is discarded and the measurement is recomputed from LiDAR depth (stereo mismatches show up as cavities deeper than the wound is wide; the phantoms reach about 0.65). The rejected depth and the reason are recorded under `quality.multiview`.
7. **Volume confidence.** `volume_estimate.confidence` is `medium` unless a reason applies, in which case it is `low` (most likely an underestimate): depth below 7 mm with LiDAR-only depth (the rule is skipped when the depth comes from stereo), fewer than 80 % of wound pixels with depth samples, or a reference plane fitted to the wider annulus instead of the peri-wound ring. The thresholds come from 20 phantom scans (Rev C, 2026-12-01/02) where LiDAR-only volume was within -30 % to +10 % of truth for depths of at least 7 mm and 20-87 % too low below that.
8. Writes `processed/{scanId}/measurements.json` (assets bucket) and `geometry.npz` (state bucket). The JSON also carries the `volume_estimate` object and a `quality` block, including `depthSource` (`lidar` or `multiview`) and the `multiview` details (see [Data Model](#data-model)).

### Multi-view depth refinement

ARKit LiDAR depth is interpolated from a sparse dot pattern and smooths narrow or shallow cavities (the phantoms read 20-87 % too shallow). During a **sweep capture** the phone moves across the wound, so the RGB frames see it from several positions. Their parallax measures the surface at RGB resolution, and ARKit's per-frame `cameraTransform` makes the result metric without an extra scale step. The implementation is `woundlib/multiview.py` (numpy only, CPU-bound).

1. **Pose handling.** `cameraTransform` (ARKit, column-major, world-from-camera, metres, axes x right / y up / z back) is converted to OpenCV axes in millimetres.
2. **View selection.** Frames other than the reference (best) frame whose camera is 8-150 mm from the reference are candidates; up to 8 are chosen by greedy farthest-point selection so both sweep directions and several baselines are covered. At least 2 views are needed, otherwise LiDAR is kept with the reason (for example "camera moved only N mm during the capture").
3. **Per-view scale calibration.** ARKit tracking can misjudge the distance travelled by several per cent. For each view, a coarse half-resolution sweep against the LiDAR depth of the flat surround (outside the wound, dilated by 6 px) gives a translation scale (median of LiDAR depth over stereo depth, two passes). Views needing more than 25 % rescaling, or that cannot be calibrated, are dropped; fewer than 2 calibrated views keeps LiDAR.
4. **Plane sweep.** For each pixel of the region around the wound (wound plus ring, dilated by 4 px, with a 12 px margin), depth hypotheses from -8 mm to +25 mm around the LiDAR depth in 1 mm steps are projected into every source view and scored by normalised cross-correlation (7x7 window, brightness-invariant). Per hypothesis the mean cost of the best half of the views is kept (robust to occlusion and glints), smoothed over 5x5, and the minimum is refined to sub-step precision.
5. **Confidence filtering.** Only textured pixels (grey-level standard deviation of at least 2) with a clear, unique minimum (cost at most 0.6, peak ratio at most 0.92) that agree with their 11x11 neighbourhood (within 2 mm of the local median) are kept. If stereo is confident on less than 35 % of the wound, LiDAR depth is kept.
6. **Correction.** The stereo-minus-LiDAR correction is diffused into the pixels without a confident match and faded out at the edge of the region, so the result falls back smoothly to LiDAR where stereo has no information. `quality.multiview` records the frames and baselines used, the per-view scales, confident fractions and the median and 95th-percentile wound correction in millimetres.



### Step 4 - GENERATE_DIAGRAMS

Produces `diagram_top.svg` (top view of the outline, ring, length and width axes, and a scale bar; 480 px) and `diagram_cross.png` (height profile along the length axis through the centroid; 900x440 px, 2x supersampled). Both carry the footer *"Objective measurements only. Not a diagnosis."* and are written to `processed/{scanId}/`. Only numpy and Pillow are used (no OpenCV or SciPy).

### Step 5 - NARRATE

See [Narration and Guardrail Pipeline](#narration-and-guardrail-pipeline). Writes `processed/{scanId}/narration.txt`.

### Pipeline constants

| Constant | Value | Where |
|----------|-------|-------|
| Valid depth range | 0.05-3.0 m | `steps.py` |
| Minimum centre depth validity | 0.3 | `steps.py` |
| Frame score weights | 0.7 sharpness / 0.3 depth validity | `steps.py` |
| Analysis grid long side | 1024 px | `imaging.py` |
| Wound area bounds | 0.05 % - 50 % of frame | `segmentation.py` |
| Locator working scale | 1/4 of the analysis grid | `segmentation.py` |
| Container area / solidity / aspect | 2 %-60 % of frame / at least 0.85 / at most 2.5 | `segmentation.py` |
| Located region area / aspect / mean colour difference | 0.4 %-60 % of container / at most 3.5 / at least 0.30 | `segmentation.py` |
| SAM mask vs. located region | IoU at least 0.20, or cover at least 0.70 with growth at most 6x | `segmentation.py` |
| Wound vs. container size / minimum solidity | at most 60 % / 0.60 | `segmentation.py`, `steps.py` |
| Maximum measured wound length | 150 mm | `steps.py` |
| Depth-fallback max area / plane RMSE / min recess | 12 % / 1.5 mm / 1.2 mm | `segmentation.py` |
| Peri-wound ring width | 20 mm | `geometry.py` |
| Plane RANSAC | 300 iterations, 1.5 mm inliers | `geometry.py` |
| Depth percentile | 99 | `geometry.py` |
| Frames per capture | 5 (default) to 40 | `steps.py`, `api_handler`, `upload_coordinator` |
| Stereo views / baseline / minimum views | at most 8 / 8-150 mm / 2 | `multiview.py` |
| Stereo depth search | -8 to +25 mm around LiDAR, 1 mm step | `multiview.py` |
| Stereo match filters | cost at most 0.6, peak ratio at most 0.92, spike at most 2 mm, texture std at least 2 | `multiview.py` |
| Stereo view scale tolerance / minimum confident wound fraction | 25 % / 35 % | `multiview.py` |
| Stereo safety limit | depth at most 0.8 x wound width | `steps.py` |
| Volume confidence thresholds | depth at least 7 mm (LiDAR only); at least 80 % of wound with depth | `geometry.py` |

---

## Narration and Guardrail Pipeline

`narration.narrate()` turns the six values (length, width, bed area, depth, peri-wound area and the estimated volume in ml) into one paragraph and only accepts text that passes every check.

```
For each model in NARRATE_MODEL_IDS (gpt-oss-120b, then Llama 3.3 70B):
  up to 2 attempts:
    1. Bedrock Converse (system prompt + measurements + definitions; temperature 0.3, maxTokens 1500)
         - no guardrail on the request (the system prompt lists the forbidden topics and would trip it)
    2. clean(): strip markdown, normalise unicode punctuation, collapse whitespace
    3. local checks:  >= 50 words | all 6 values present, formatted exactly | no clinical vocabulary (regex)
    4. ApplyGuardrail on the OUTPUT (version 2)
    -> first text that passes everything wins (source = "bedrock")
  model error (unavailable, throttled) -> skip to the next model
If every attempt fails -> deterministic template (also run through the guardrail) (source = "template")
If the template is rejected too -> RuntimeError (step fails, Step Functions retries, then FAILED)
```

The system prompt asks for 70-110 words in one plain-text paragraph, every value with its unit (calling the volume an estimate), and **no** diagnosis, staging, severity, healing assessment, prognosis, normal-range comparison or treatment advice.

**Bedrock Guardrail** (`IaC/lib/constructs/bedrock.ts`)

| Policy | Configuration |
|--------|---------------|
| Denied topics (STANDARD tier) | `MedicalDiagnosis`, `WoundStaging`, `TreatmentRecommendation`, `Prognosis` |
| Content filters | HATE, INSULTS, SEXUAL, VIOLENCE, MISCONDUCT at HIGH on input and output; PROMPT_ATTACK HIGH on input only |
| Cross-region | `guardrail-profile/us.guardrail.v1:0` (required by the STANDARD tier) |
| Versions | v1 (original wording, kept for rollback) and v2 (tightened wording, **in use**, `RETAIN` removal policy). Versions are immutable; a wording change needs a new `CfnGuardrailVersion` |
| Blocked message | "I can only report objective wound measurements. I cannot provide diagnoses, staging, treatment recommendations, or prognoses." |

Per the comment in `bedrock.ts` (2026-11-11), v2 was measured on 25 factual narrations from 4 models plus 12 clinical probes: 0/25 narrations wrongly blocked and 12/12 probes blocked, versus 19/25 wrongly blocked with v1.

---

## Data Flows

### Upload Flow

```
1. iOS captures a sweep of up to 12 frames (or a 5-frame burst), each with RGB + depth + confidence + intrinsics + metadata (including `cameraTransform`). The session sent to POST /scans carries `frameCount`, `captureMode`, `frameIntervalMs`, app and device info, `guidanceEnforced`, `captureGuidance` (strings only, because DynamoDB rejects floats) and the optional `label`
2. POST /scans (session JSON) -> ApiHandlerLambda
     - creates DynamoDB item { id: <uuid4>, status: "UPLOADING", session: <body> }
     - clamps session.frameCount to 1-40 (5 when absent or invalid) and writes it back into the stored session
     - generates 5 presigned PUT URLs per frame (25 for a burst; SigV4, 3600 s)
     - returns { scanId, uploadUrls }
3. iOS PUTs each file to its presigned URL (up to 6 in parallel, no Content-Type header)
     -> s3://<assets>/scans/{scanId}/frames/frame_{1..frameCount}_{rgb.jpg|depth.bin|confidence.bin|intrinsics.json|metadata.json}
4. Each ObjectCreated event (prefix scans/) -> SQS -> UploadCoordinatorLambda:
     - scanId = second path segment of the key
     - if scan.status != UPLOADING -> ignore (already claimed)
     - count objects under scans/{scanId}/frames/ ; if < 5 x session.frameCount (25 for a burst, 60 for the app's sweep) -> return
     - conditional UpdateItem  UPLOADING -> PROCESSING   (ConditionExpression status = :old)
         -> only one of the parallel invocations wins
     - StartExecution (name "scan-{scanId}", input { scanId, bucket, prefix, session })
     - stores executionArn on the item
     - on failure: status = FAILED, error = "Failed to start processing: ...", exception re-raised (SQS retry -> DLQ after 3 receives)
```

### Processing and Status Lifecycle

```
UPLOADING --(all files present)--> PROCESSING --(workflow succeeds)--> COMPLETE
                                       |
                                       +------(any step fails)-----> FAILED   (error, failedStep, failedAt)
```

The state machine itself writes `PROCESSING` (with `executionArn`, `startedAt`, and removes any previous `error`), then `COMPLETE` (with `completedAt`, `segmentation` = method used, `narrationSource`) or `FAILED`.

### Results Retrieval

```
1. iOS polls GET /scans/{id}/status every 3 s (maximum 60 attempts, 3 minutes)
2. On COMPLETE: GET /scans/{id}/results
     - ApiHandlerLambda reads processed/{id}/measurements.json and narration.txt from S3
     - returns presigned GET URLs (3600 s) for diagram_top.svg and diagram_cross.png
3. iOS downloads the two diagrams directly from S3 with the presigned URLs
```

### Failure Handling

| Situation | Behaviour |
|-----------|-----------|
| Fewer files uploaded than announced | Scan stays `UPLOADING`; nothing times it out |
| SQS message processing error | Retried; after 3 receives moved to the DLQ |
| Deterministic pipeline problem (bad depth, no wound found, segmentation quality gate, zero or implausible measurement) | `PipelineError`, no retry, scan `FAILED` with a readable message that the status endpoint returns to the app |
| Transient error (SageMaker cold start, Bedrock throttling) | Retried per [Retry policy](#retry-policy) |
| Segmentation unavailable after retries | Depth-based fallback, otherwise `FAILED` |
| Narration rejected by every model | Deterministic template; `FAILED` only if the template is also rejected |

---

## API Reference

**Base URL:** `https://7vo1pzlg1f.execute-api.us-east-1.amazonaws.com` · **Format:** JSON over HTTPS · **Authentication:** none (see [Known Limitations](#known-limitations)) · **Region:** `us-east-1`

### POST /scans

Creates a scan and returns the presigned URLs for the 25 capture files.

**Request body** - any JSON object. It is stored under `session` without validation, except `frameCount`: the number of frames the client will upload, clamped to 1-40 (5 when absent or not a number) and written back into the stored session. The iOS app sends:

```json
{
  "capturedAt": "2026-11-16T14:03:21Z",
  "frameCount": 5,
  "frameIntervalMs": 500,
  "appVersion": "1.0"
}
```

**Response `200`**

```json
{
  "scanId": "6e5cb8b3-94b6-4bad-be07-8e17339f07ef",
  "uploadUrls": {
    "frame_1_rgb.jpg": "https://<bucket>.s3.amazonaws.com/scans/<scanId>/frames/frame_1_rgb.jpg?X-Amz-...",
    "frame_1_depth.bin": "https://...",
    "frame_1_confidence.bin": "https://...",
    "frame_1_intrinsics.json": "https://...",
    "frame_1_metadata.json": "https://...",
    "... frames 2 to frameCount ...": "..."
  }
}
```

Upload each file with an HTTP `PUT` of the raw bytes to its URL. URLs are valid for **3600 s**. Do not add a signed `Content-Type`; the URLs are signed without one. A body that is not valid JSON results in `500`; valid JSON that is not an object is treated as `{}` (5 frames). The response contains `5 x frameCount` URLs (25 by default).

### GET /scans/{scanId}/status

**Response `200`**

```json
{ "scanId": "6e5cb8b3-94b6-4bad-be07-8e17339f07ef", "status": "PROCESSING" }
```

`status` is one of `UPLOADING`, `PROCESSING`, `COMPLETE`, `FAILED`.

When `status` is `FAILED`, the response also carries the failure reason and the step that failed, so the app can show a specific message instead of a generic error:

```json
{
  "scanId": "6e5cb8b3-94b6-4bad-be07-8e17339f07ef",
  "status": "FAILED",
  "error": "The segmented region touches the image edge, so it is not an isolated wound. Centre the wound in the frame and rescan.",
  "failedStep": "SEGMENT"
}
```

`error` is the message stored by the workflow with its `<STEP> failed: ` prefix removed, capped at 500 characters; it falls back to `Scan processing failed.` when none is stored. `failedStep` is omitted if unknown.

| Code | Body | Cause |
|------|------|-------|
| 200 | `{scanId, status}` (plus `error`, `failedStep` when `FAILED`) | Scan found |
| 400 | `{"error": "Missing scanId"}` | No path parameter |
| 404 | `{"error": "Scan not found"}` | Unknown `scanId` |

### GET /scans/{scanId}/results

**Response `200`** (status `COMPLETE`) - values below are illustrative:

```json
{
  "scanId": "6e5cb8b3-94b6-4bad-be07-8e17339f07ef",
  "status": "COMPLETE",
  "measurements": {
    "length_mm": 42.3,
    "width_mm": 28.7,
    "bed_area_cm2": 9.84,
    "depth_mm": 6.2,
    "peri_wound_area_cm2": 31.42,
    "volume_ml": 2.95,
    "units": { "length_mm": "mm", "width_mm": "mm", "bed_area_cm2": "cm2", "depth_mm": "mm", "peri_wound_area_cm2": "cm2", "volume_ml": "ml" },
    "volume_estimate": {
      "isEstimate": true,
      "confidence": "medium",
      "reasons": [],
      "method": "column sum below the peri-wound reference plane (LiDAR only)"
    },
    "meta": {
      "scanId": "6e5cb8b3-94b6-4bad-be07-8e17339f07ef",
      "segmentation": "sam_vit_b_located",
      "samScore": 0.97,
      "periWoundRingMm": 20.0,
      "quality": { "plane_source": "peri_wound_ring", "plane_rmse_mm": 0.4, "ring_coverage": 0.98, "depthSource": "lidar", "multiview": { "used": false, "reason": "..." }, "...": "..." },
      "generatedAt": "2026-11-16T14:05:02Z"
    }
  },
  "diagrams": {
    "diagram_top": "https://<bucket>.s3.amazonaws.com/processed/<scanId>/diagram_top.svg?X-Amz-...",
    "diagram_cross": "https://<bucket>.s3.amazonaws.com/processed/<scanId>/diagram_cross.png?X-Amz-..."
  },
  "narration": "This summary lists the objective measurements taken from a 3D LiDAR scan. ..."
}
```

`diagrams` URLs are presigned GET URLs valid for 3600 s.

| Code | Body | Cause |
|------|------|-------|
| 200 | as above | Scan `COMPLETE` |
| 400 | `{"error": "Missing scanId"}` | No path parameter |
| 404 | `{"error": "Scan not found"}` | Unknown `scanId` |
| 409 | `{scanId, status, error: "Results not available. Scan is currently <status>."}` | Scan is `UPLOADING` or `PROCESSING` |
| 422 | `{scanId, status: "FAILED", error: "<message>"}` | Pipeline failed; same cleaned `error` as the status endpoint (step prefix removed, capped at 500 characters) |
| 500 | `{"error": "measurements.json not found in S3."}` or `narration.txt ...` | Scan marked `COMPLETE` but an output file is missing |

Any other path returns the API Gateway default `404 {"message":"Not Found"}`.

### Example session (curl)

```bash
API=https://7vo1pzlg1f.execute-api.us-east-1.amazonaws.com

# 1. Create the scan
curl -s -X POST "$API/scans" -H 'content-type: application/json' -d '{"device":"curl"}' > scan.json
SCAN_ID=$(jq -r .scanId scan.json)

# 2. Upload one file (repeat for every name in uploadUrls: 25 for the default 5 frames)
URL=$(jq -r '.uploadUrls["frame_1_rgb.jpg"]' scan.json)
curl -s -X PUT --data-binary @frame_1_rgb.jpg "$URL"

# 3. Poll, then fetch
curl -s "$API/scans/$SCAN_ID/status"
curl -s "$API/scans/$SCAN_ID/results" | jq .
```

`Backend/tests/e2e_api.py` automates exactly this flow (`python e2e_api.py BUNDLE_DIR [--api URL]`).

---

## Data Model

### DynamoDB - `wound-scan-poc-session-schema`

Partition key `id` (string, the `scanId`). `status` is an ordinary attribute, not part of the key.

| Attribute | Written by | Description |
|-----------|-----------|-------------|
| `id` | ApiHandler | UUID v4 |
| `status` | ApiHandler, UploadCoordinator, state machine | `UPLOADING` / `PROCESSING` / `COMPLETE` / `FAILED` |
| `session` | ApiHandler | Client-supplied JSON, stored as received |
| `executionArn` | UploadCoordinator, `MarkProcessing` | Step Functions execution ARN |
| `startedAt` | `MarkProcessing` | Execution start time |
| `completedAt` | `MarkComplete` | Time of completion |
| `segmentation` | `MarkComplete` | `sam_vit_b_located`, `sam_vit_b` or `depth_fallback` |
| `narrationSource` | `MarkComplete` | `bedrock` or `template` |
| `error` | `MarkFailed`, UploadCoordinator | Failure message stored as `<STEP> failed: ...` (the API returns it without the prefix) |
| `failedStep` / `failedAt` | `MarkFailed` | `START`, `PREPROCESS`, `SEGMENT`, `COMPUTE`, `GENERATE_DIAGRAMS` or `NARRATE`, and when |

### S3 layout

```
Assets bucket (wound-scan-poc-assets-<account>-us-east-1-an)
├── scans/{scanId}/frames/
│     frame_{1..N}_rgb.jpg            JPEG, RGB, sensor (landscape) orientation
│     frame_{1..N}_depth.bin          float32 little-endian, metres, row-major (256x192 or 256x144)
│     frame_{1..N}_confidence.bin     uint8, same grid, ARKit confidence 0-2
│     frame_{1..N}_intrinsics.json    { fx, fy, cx, cy, width, height }  (full-resolution RGB)
│     frame_{1..N}_metadata.json      { frameIndex, timestamp, capturedAt, deviceOrientation, cameraTransform, + QA fields }   (N = session.frameCount: 5 for a burst, up to 12 from the app's sweep, up to 40 accepted)
└── processed/{scanId}/
      measurements.json  diagram_top.svg  diagram_cross.png  narration.txt   (measurements.json now includes volume)

State bucket (wound-scan-poc-sf-state-<account>-us-east-1-an)
└── work/{scanId}/
      best_rgb.jpg  preprocess.npz  preprocess.json  segment.npz  segment.json
      mask.png  ring.png  overlay.jpg  geometry.npz  narrate.json
```

Depth pixel `(u, v)` maps to RGB pixel `((u + 0.5) * W / w - 0.5, (v + 0.5) * H / h - 0.5)`; the depth map covers the same field of view as the RGB frame.

### `measurements.json`

| Field | Type | Description |
|-------|------|-------------|
| `length_mm`, `width_mm`, `depth_mm` | number | Millimetres, 1 decimal |
| `bed_area_cm2`, `peri_wound_area_cm2` | number | Square centimetres, 2 decimals |
| `volume_ml` | number | Estimated volume below the reference plane, millilitres, 2 decimals |
| `volume_estimate` | object | `isEstimate` (always `true`), `confidence` (`medium` or `low`), `reasons` (list of strings, empty when `medium`), `method` (`column sum below the peri-wound reference plane (LiDAR only)` or `(LiDAR refined by multi-view stereo)`) |
| `units` | object | Unit label per measurement |
| `meta.scanId`, `meta.generatedAt` | string | Identity and UTC timestamp |
| `meta.segmentation` | string | `sam_vit_b_located` (wound located, SAM mask confirmed), `sam_vit_b` (centre or container prompt) or `depth_fallback` |
| `meta.samScore` | number or null | Predicted IoU of the chosen SAM mask |
| `meta.periWoundRingMm` | number | 20.0 |
| `meta.quality` | object | `plane_source`, `plane_points`, `plane_rmse_mm`, `max_recess_mm`, `mean_recess_mm`, `max_raise_mm`, `perimeter_mm`, `ring_coverage`, `camera_distance_mm`, `wound_valid_fraction`, `wound_pixels`, `depthSource` (`lidar` or `multiview`), `multiview` (`used`, `reason` when not used, and when used: `frames`, `baselinesMm`, `viewScales`, `woundConfidentFraction`, `ringConfidentFraction`, `woundCorrectionMedianMm`, `woundCorrectionP95Mm`, `seconds`) |

The API returns this object unchanged under `measurements`. The iOS app decodes the five original fields plus the optional `volume_ml` and `volume_estimate` (`isEstimate`, `confidence`, `reasons`); scans processed before the volume field existed have no volume and the app then shows five cards.

---

## Configuration

### CDK Structure

Configuration is a typed object per environment, not YAML or `tfvars`: `IaC/lib/config/poc.ts` implements `EnvironmentConfig` (`IaC/lib/types/environment.ts`) and `getConfig()` (`config.ts`) selects it. The environment is required on every CDK command: `-c environment=poc`. `poc` is the only environment defined.

### Deployment Target

| Setting | Value |
|---------|-------|
| Account | `962524581373` |
| Region | `us-east-1` |
| Identifier / environment | `wound-scan` / `poc` (resource prefix `wound-scan-poc`) |

### Stacks

| Stack | Contents | Depends on |
|-------|----------|-----------|
| `BucketStack` | Assets bucket + KMS key, Step Functions state bucket + KMS key | - |
| `DBStack` | DynamoDB session table + KMS key | - |
| `QueueStack` | SQS queue + DLQ, S3 event notification (`scans/`) | BucketStack |
| `AIMLStack` | Bedrock guardrail (+ versions 1 and 2), SageMaker model/endpoint config/endpoint | - |
| `ComputeStack` | Pipeline layer, 7 Lambdas with roles and log groups, HTTP API and routes | Bucket, DB, Queue, AIML |
| `StepFunctionsStack` | State machine, its log group | Compute, Bucket, DB |

`AIMLStack` exports the outputs `SamEndpointName` and `GuardrailVersion`.

### Key Configuration Values (`IaC/lib/config/poc.ts`)

| Area | Setting | Value |
|------|---------|-------|
| SQS | Visibility timeout (queue and DLQ) | 180 s |
| SQS | `maxReceiveCount` before DLQ | 3 |
| Step Functions | Timeout / log level / log retention | 900 s / `ALL` / 30 days |
| SageMaker | Endpoint name | `wound-scan-poc-sam-endpoint` |
| SageMaker | Serverless memory / max concurrency | 6144 MB / 2 |
| SageMaker | Log group (existing, referenced not created) | `/aws/sagemaker/Endpoints/wound-scan-poc-sam-endpoint` |
| SageMaker | Model artifact | `Backend/sagemaker/sam/build/model.tar.gz` |
| SageMaker | Worker settings (container env) | `SAGEMAKER_MODEL_SERVER_WORKERS=1`, `MMS_DEFAULT_WORKERS_PER_MODEL=1` |
| Bedrock | Narration models | `openai.gpt-oss-120b-1:0,us.meta.llama3-3-70b-instruct-v1:0` |
| S3 | Presigned CORS | assets bucket only; origins default to `*` |
| DynamoDB | Contributor Insights | enabled |

Lambda memory and timeouts are listed under [Compute](#compute-lambda-functions). The config also defines `stepFunctions.sageMaker` (`jobName`, `logRetentionDays`) and a per-Lambda `layerEnabled` flag; neither is used by the current deployment.

### Resource Name Reference

| Resource | Name |
|----------|------|
| API | `wound-scan-poc-scans-gateway` |
| State machine | `wound-scan-poc-workflow` |
| DynamoDB table | `wound-scan-poc-session-schema` |
| Queue / DLQ | `wound-scan-poc-assets-sqs` / `wound-scan-poc-assets-sqs-dlq` |
| Layer | `wound-scan-poc-pipeline-deps` |
| Guardrail | `wound-scan-poc-narrate-guardrail` |
| SageMaker endpoint | `wound-scan-poc-sam-endpoint` |
| Lambda functions | `apihandlerlambda-poc`, `uploadcoordinatorlambda-poc`, `preprocesslambda-poc`, `segmentlambda-poc`, `computelambda-poc`, `generatediagramslambda-poc`, `narratelambda-poc` |

---

## Architectural Decisions

### 1. S3 -> SQS -> coordinator Lambda -> Step Functions

**Decision**: The app uploads the capture files (25 for a burst, up to 200 for a 40-frame sweep) directly to S3; a coordinator Lambda, fed by an SQS queue, starts the workflow only when all announced files are present.

**Rationale**: Presigned uploads keep large binaries off API Gateway and Lambda. SQS buffers the near-simultaneous events (one per file) and provides retries and a DLQ. The coordinator claims the scan with a conditional `UpdateItem` (`UPLOADING` -> `PROCESSING`), so exactly one of the parallel invocations starts the execution. The execution name `scan-{scanId}` is additionally unique per scan.

### 2. Step Functions exchanging data through S3

**Decision**: Every step reads its inputs from and writes its outputs to S3; only small JSON summaries travel through the state machine.

**Rationale**: Frames, depth maps and masks are far larger than a state payload. Intermediates live in a separate state bucket (`work/`) so the assets bucket holds only inputs and published results.

### 3. Single shared `woundlib` package in a Lambda layer

**Decision**: All five steps are thin handlers over one package, shipped with numpy and Pillow in one layer. The imaging code uses only numpy and Pillow.

**Rationale**: One implementation to test offline (`local_run.py`, `test_pipeline.py`) and a dependency set small enough for a Lambda layer.

### 4. SAM on SageMaker Serverless (CPU) instead of a real-time GPU endpoint

**Decision**: The endpoint keeps the name of the earlier real-time GPU endpoint but runs on Serverless Inference (CPU, 6144 MB, max concurrency 2).

**Rationale**: Pay-per-request with no idle cost, at proof-of-concept volume (a few scans a day, per the config comment). The trade-off is a 30-90 s cold start, which is absorbed by a 180 s Lambda timeout, a 120 s endpoint read timeout and a patient SEGMENT retry policy.

### 5. Depth-based fallback only after SAM retries are exhausted

**Decision**: Transient SAM errors are retried by Step Functions; the depth fallback runs only on the final attempt.

**Rationale**: SAM gives the better outline, so a cold start should not silently degrade quality. The fallback is deliberately strict (flat surroundings, low plane RMSE, compact recess) and fails the scan rather than returning implausible numbers.

### 5b. Locate the wound before choosing a SAM mask

**Decision**: SEGMENT does not trust SAM's highest-scoring mask for a centre prompt. A locator finds the surface the wound sits on and the most salient compact region on it (colour plus LiDAR relief); SAM is prompted again on that region, with negative points on the surrounding surface, and the final mask must agree with it. If SAM and the locator disagree, the scan fails.

**Rationale**: When the wound is not exactly centred, SAM's most confident mask is the whole plate, limb or table. Refusing to report numbers for an outline the model does not confirm is preferred over a confident but wrong measurement. The quality gates (isolated region, size relative to the surface, solidity, maximum length of 150 mm) turn residual failures into a message asking the user to recentre and rescan.

### 6. Measurements on the reference plane

**Decision**: Length, width and area are measured on the wound outline projected onto a plane fitted to the surrounding skin; depth is the 99th-percentile recess below that plane.

**Rationale**: This makes the values describe the wound opening on the skin surface rather than the 3D bed surface, and keeps the result independent of camera tilt. The 99th percentile limits the effect of isolated noisy depth samples.

### 7. Narration is constrained by three independent layers

**Decision**: Prompt restrictions, local checks (value presence, banned-term regex, minimum length) and a Bedrock Guardrail on the output, with a deterministic template as the last resort.

**Rationale**: The product reports objective measurements only. The guardrail is applied to the output rather than the request because the system prompt itself names the forbidden topics. A template guarantees a narration even when every model fails.

### 8. Models available on the account

**Decision**: `openai.gpt-oss-120b-1:0` first, `us.meta.llama3-3-70b-instruct-v1:0` as fallback.

**Rationale**: Per the configuration comment, Claude is not available on this account (Marketplace payment instrument). `gpt-oss-120b` passes the v2 guardrail; Llama 3.3 70B is the fallback. The list is a plain config value and can be changed without code changes.

### 9. Versioned, immutable guardrail

**Decision**: The Lambda pins `BEDROCK_GUARDRAIL_VERSION` to version 2; version 1 is kept.

**Rationale**: `DRAFT` is mutable. A published version is a stable contract, and keeping v1 allows rollback.

### 10. DynamoDB keyed by `id` only

**Decision**: `status` is a plain attribute updated in place.

**Rationale**: An earlier delete-by-`{id,status}` plus put approach failed with a key-schema `ValidationException`. In-place updates with a condition expression are also what make the claim in decision 1 atomic.

### 11. S3 notification defined in `QueueStack`

**Decision**: The bucket is imported by ARN inside `QueueStack` before the notification is added.

**Rationale**: Adding the SQS destination from `BucketStack` would embed the queue ARN in the bucket stack and create a cyclic cross-stack dependency.

### 12. Per-store customer-managed KMS keys and account-regional bucket names

**Decision**: One CMK each for the assets bucket, state bucket and DynamoDB; buckets use `BucketNamespace.ACCOUNT_REGIONAL` (suffix `-an`).

**Rationale**: Separate keys allow separate access control per data store; the account-regional namespace avoids global bucket-name collisions.

### 13. Multi-view stereo to correct LiDAR depth on sweep captures

**Decision**: When the phone is swept across the wound, COMPUTE refines the best frame's LiDAR depth with LiDAR-guided plane-sweep stereo against up to 8 other frames, calibrates each view's translation against LiDAR on the flat surround, and keeps LiDAR wherever stereo is not confident. A stereo result deeper than 0.8x the wound width is discarded.

**Rationale**: LiDAR depth smooths narrow and shallow cavities, so depth and volume read 20-87 % low on the phantoms. Parallax between RGB frames measures the surface directly, and ARKit poses make it metric. Stereo is guided by LiDAR (a bounded search around it) so a failed match degrades to the previous behaviour; the refinement never fails a scan and can be switched off with `MULTIVIEW_DEPTH=0`. The cost is CPU time and memory, hence COMPUTE's 300 s / 4096 MB.

### 14. Volume is always reported as an estimate with a confidence flag

**Decision**: `volume_ml` is the column sum of recess below the peri-wound reference plane, delivered with `volume_estimate` (`isEstimate: true`, `confidence`, `reasons`, `method`); the narration calls it an estimate.

**Rationale**: On the Rev C phantoms LiDAR-only volume was within -30 % to +10 % of truth for depths of at least 7 mm and 20-87 % low below that. A `low` confidence tells consumers that the value is most likely an underestimate and why, instead of presenting a precise-looking number.

### 15. Variable frame count announced by the client

**Decision**: `POST /scans` clamps `session.frameCount` to 1-40 and stores it; the same value drives the number of presigned URLs, the coordinator's expected file count and the number of frames PREPROCESS reads.

**Rationale**: Sweeps need more frames than the 5-frame burst (the app sends up to 12; the backend uses at most 9 of them for stereo, a reference plus 8 views, and the rest are spares for blurred frames). A single server-side value keeps the three components consistent and bounds the work a client can request.

---

## CDK & Source Code Structure

### Directory Layout

```
PoC-woundscan/
├── Docs/
│   ├── TECHNICAL_DOCUMENTATION.md        # This file
│   └── Albacete MedDev.jpeg              # Solution architecture diagram
│
├── IaC/                                   # AWS CDK v2 app (TypeScript)
│   ├── bin/app.ts                         # Entry point: requires -c environment=<env>
│   ├── cdk.json                           # app: "npx tsc && npx tsx bin/app.ts"
│   ├── lib/
│   │   ├── config/{config.ts,poc.ts}      # getConfig() and the `poc` environment
│   │   ├── types/environment.ts           # EnvironmentConfig interfaces
│   │   ├── stacks/                        # bucket, db, queue, ai, compute, step-functions
│   │   └── constructs/                    # s3, kms, dynamodb, sqs, lambda, iam, cloudwatch,
│   │                                      # apigateway, stepfunctions, sagemaker, bedrock
│   ├── test/ia_c.test.ts                  # Placeholder (commented out)
│   └── cdk.out/                           # Synthesized templates (generated)
│
├── Backend/
│   ├── lambdas/
│   │   ├── api_handler/index.py           # POST /scans, GET status, GET results
│   │   ├── upload_coordinator/index.py    # SQS -> count files -> StartExecution
│   │   └── step_functions/
│   │       ├── preprocess|segment|compute|generate_diagrams|narrate/index.py   # thin handlers
│   │       └── shared/
│   │           ├── requirements.txt       # numpy, pillow (layer)
│   │           └── woundlib/              # steps, imaging, segmentation, geometry,
│   │                                      # diagrams, narration, s3io
│   ├── sagemaker/sam/
│   │   ├── build_model.py                 # Builds build/model.tar.gz (downloads ~375 MB)
│   │   └── code/inference.py              # SAM inference handler for the HF container
│   └── tests/
│       ├── test_pipeline.py               # Offline pytest suite (no AWS)
│       ├── synthetic.py                   # Synthetic wound-phantom bundles with ground truth
│       ├── local_run.py                   # Runs the 5 steps locally against a fake S3
│       ├── e2e_api.py                     # End-to-end run against the deployed API
│       ├── replay_local.py                # Replays captured scans (synced from S3) through the steps locally
│       ├── fiducial_scale_check.py        # LiDAR scale check from the phantom plate's four fiducial dots
│       ├── test_fiducial_scale.py         # pytest for the fiducial check (synthetic plate)
│       └── sam_demo.py, sam_gray_sets.py  # SAM contact sheets / greyscale sets on real photos
│
└── iOS/
    ├── AlbaceteMedDev.xcodeproj
    └── AlbaceteMedDev/
        ├── Resources/{Info.plist,Assets.xcassets}   # app icon
        └── Sources/{App,Capture,Networking,Results,Views,Constants}/
              # Capture/: ARLiDARCaptureSession (burst + sweep, guidance), CaptureViewModel, CaptureView
              # Constants/AppConstants.swift: API, Capture (mode, sweep thresholds), Guidance, Polling
```

### Key CDK Resources by Stack

| Stack | Key resources |
|-------|---------------|
| BucketStack | 2 S3 buckets (versioned, SSE-KMS), 2 KMS keys |
| DBStack | 1 DynamoDB `TableV2`, 1 KMS key |
| QueueStack | 1 SQS queue, 1 DLQ, 1 S3 notification (custom resource) |
| AIMLStack | 1 Bedrock guardrail, 2 guardrail versions, SageMaker model + endpoint config + serverless endpoint, SageMaker execution role, model artifact asset |
| ComputeStack | 1 Lambda layer, 7 Lambdas, 7 roles, 7 log groups, 1 SQS event source mapping, 1 HTTP API with 3 routes |
| StepFunctionsStack | 1 state machine (+ generated role), 1 log group |

### Offline Test Suite

The suite in `Backend/tests` needs `numpy`, `pillow`, `boto3` (imported at module level by `woundlib`, no AWS credentials or calls) and `pytest`. It has 13 tests, all passing at the time of writing (`python -m pytest -q`, about 11 s). `test_pipeline.py` has eleven. For each of three synthetic phantoms (`ellipse-42x29x6`, `round-30x30x4`, `long-60x20x3`) it runs the five steps with a fake SAM and the template narration, and asserts against exact ground truth:

| Measurement | Tolerance |
|-------------|-----------|
| Length, width | 1.0 mm |
| Depth | 0.5 mm |
| Bed area, peri-wound area | 5 % |
| Volume (paraboloid cavity, exact) | 8 % |

The same test checks that frame 4 (the sharp one) is selected and that `volume_estimate` is flagged as an estimate with confidence `medium` when depth is at least 7 mm and `low` otherwise. The other `test_pipeline.py` tests cover:

| Test | What it verifies |
|------|------------------|
| `test_sweep_multiview_recovers_cavity_depth` | A synthetic 7-frame sweep whose LiDAR is blurred so the cavity reads under 70 % of its true depth (reproducing the real phantom failure). With `MULTIVIEW_DEPTH=0` LiDAR is too shallow; with stereo on, `depthSource` is `multiview`, depth is within 1.0 mm, volume within 12 %, bed area within 5 % and volume confidence is `medium` |
| `test_burst_capture_keeps_lidar_depth` | A burst capture (camera barely moves) skips stereo and reports `depthSource = lidar` |
| `test_pose_convention_and_view_selection` | ARKit-to-OpenCV pose conversion (millimetres, forward and down axes) and that view selection drops a 3 mm baseline and keeps both ends of a sweep |
| `test_frame_count_from_session` | Frame count defaults to 5, honours `session.frameCount`, clamps to 40 and ignores invalid values |
| `test_volume_confidence` | The `medium`/`low` rules, including the exemption for stereo-refined depth |
| depth grid, labelling and narration helpers | Depth-grid inference for 256x192 and 256x144, connected-component labelling and hole filling, and the narration checks (now with six values) |

 `test_fiducial_scale.py` (two tests) checks the fiducial scale tool on a synthetic plate: dots detected, camera distance recovered within 3 mm and the LiDAR scale ratio within 0.03, and a clean `NO_DOTS` result when no plate is present.

**Coverage gap:** the synthetic phantoms (burst and sweep) use a fake SAM and no plate surrounds the wound, so the wound locator finds no container and SEGMENT takes the centre-prompt path (`method = sam_vit_b`). The locator, the second SAM pass and the new quality gates are **not exercised by any automated test**; they are exercised only by replaying real scans with `replay_local.py`.

**Phantom tooling**

| Script | Purpose |
|--------|---------|
| `replay_local.py RAW_DIR OUT_DIR [scanId ...]` | Replays scans synced from S3 (`aws s3 sync s3://<assets>/scans/<scanId>/ RAW_DIR/<scanId>/`) through the pipeline steps with S3 redirected to a local directory. Uses the real SAM endpoint when `SAGEMAKER_ENDPOINT_NAME` is set (needs `sagemaker:InvokeEndpoint`), caches SAM candidates in `OUT_DIR/sam_cache` so re-runs are free and deterministic, and skips NARRATE |
| `fiducial_scale_check.py` | For the W-series phantom plates (80 mm square with four dots on a concentric 64 mm square), derives the true camera distance from the dot spacing and compares it with the LiDAR depth at the dots. The ratio is the scale error that inflates every length and width (and areas by its square). Inputs: `--work OUT_DIR/state/work` or `--s3 SCAN_ID`; writes `fiducial_<id>.jpg` overlays and `fiducial_scale.json`. Phantoms only |

The CDK test file `IaC/test/ia_c.test.ts` is a commented-out placeholder and does not test anything.

---

## DevOps: AWS Access, Deployment & Maintenance

### Prerequisites

- AWS CLI v2 and credentials for account `962524581373` (see below)
- Node.js and npm (the project is typed against `@types/node` 24; CDK CLI `aws-cdk` 2.1141.0 and `aws-cdk-lib` ^2.268.0 are installed locally by `npm install`)
- Python 3 with `pip` and network access (used by CDK to bundle the layer locally; if it fails, Docker is used)
- Python 3 to run `build_model.py` (standard library only) and the optional local tests (`numpy`, `pillow`, `boto3`, `pytest`)
- Bedrock access in `us-east-1` to `openai.gpt-oss-120b-1:0` and Llama 3.3 70B (`us.meta.llama3-3-70b-instruct-v1:0`), and permission to create guardrails with the cross-region `us.guardrail.v1:0` profile
- For the iOS app: Xcode, an Apple developer team for signing, and a LiDAR-equipped iPhone (the Simulator has no LiDAR)

---

### AWS Environment Access

**Environment facts**

| Item | Value |
|------|-------|
| AWS account ID | `962524581373` |
| Region (all resources) | `us-east-1` (N. Virginia) |
| Console sign-in | `https://d-90660df536.awsapps.com/start/` |
| CDK bootstrap | Default qualifier (no custom synthesizer is configured) |

#### 1. Request access

Ask the account administrator for one of the following, scoped to the account above:

| Purpose | Minimum access |
|---------|----------------|
| Inspect and operate (logs, executions, DynamoDB, SQS, S3) | Read access to CloudWatch Logs, Step Functions, DynamoDB, SQS, S3, SageMaker, Bedrock, plus `kms:Decrypt` on the three project keys (data is encrypted with customer-managed keys) |
| Deploy with CDK | Permission to assume the CDK bootstrap roles (`cdk-*-deploy-role`, `cdk-*-file-publishing-role`, `cdk-*-lookup-role`) or equivalent administrative access in the account |

#### 2. Configure a CLI profile

IAM Identity Center (SSO):

```bash
aws configure sso --profile wound-scan-poc
# SSO start URL: <SSO_START_URL>   SSO region: <SSO_REGION>
# Account: 962524581373            Role: <PERMISSION_SET>
# Default region: us-east-1        Output: json
aws sso login --profile wound-scan-poc
```

Or an IAM role assumed from a base profile (`~/.aws/config`):

```ini
[profile wound-scan-poc]
role_arn = <ROLE_ARN_IN_ACCOUNT_962524581373>
source_profile = <BASE_PROFILE>
region = us-east-1
```

Activate it in every terminal that will run AWS or CDK commands:

```bash
export AWS_PROFILE=wound-scan-poc
export AWS_DEFAULT_REGION=us-east-1
```

#### 3. Verify the identity

```bash
aws sts get-caller-identity
```

The `Account` field **must be** `962524581373`. The CDK app pins both account and region (`env` on every stack), so deploying from another account fails.

#### 4. Console access

Sign in, select region **US East (N. Virginia)**, and use these locations:

| Need | Console location | Resource |
|------|------------------|----------|
| Workflow runs | Step Functions -> State machines | `wound-scan-poc-workflow` |
| Lambda logs | CloudWatch -> Log groups | `/aws/lambda/<function>-poc`, `/aws/states/wound-scan-poc-workflow` |
| Scan records | DynamoDB -> Tables | `wound-scan-poc-session-schema` |
| Uploaded and processed files | S3 | `wound-scan-poc-assets-962524581373-us-east-1-an` (`scans/`, `processed/`) |
| Segmentation endpoint | SageMaker AI -> Inference -> Endpoints | `wound-scan-poc-sam-endpoint` |
| Guardrail and model access | Bedrock -> Guardrails / Model access | `wound-scan-poc-narrate-guardrail` |
| Queue and failed messages | SQS | `wound-scan-poc-assets-sqs`, `wound-scan-poc-assets-sqs-dlq` |
| API | API Gateway -> APIs | `wound-scan-poc-scans-gateway` |
| Stacks | CloudFormation | `BucketStack`, `DBStack`, `QueueStack`, `AIMLStack`, `ComputeStack`, `StepFunctionsStack` |

#### 5. Smoke-test access from the CLI (read-only)

```bash
aws cloudformation describe-stacks --region us-east-1 \
  --query "Stacks[].[StackName,StackStatus]" --output table
aws stepfunctions list-state-machines --region us-east-1 \
  --query "stateMachines[?name=='wound-scan-poc-workflow']"
aws sagemaker describe-endpoint --endpoint-name wound-scan-poc-sam-endpoint \
  --region us-east-1 --query EndpointStatus
```

#### Finding the API URL

The API endpoint is not a CloudFormation output:

```bash
aws apigatewayv2 get-apis --region us-east-1 \
  --query "Items[?Name=='wound-scan-poc-scans-gateway'].ApiEndpoint" --output text
```

---

### Build the SAM model artifact (required before any `cdk` command)

`model.tar.gz` is **not versioned** because of its size (~375 MB), and `build/` is git-ignored, so every fresh clone lacks it. Without the file, `AIMLStack` throws `SAM model artifact not found` while the CDK app is being synthesized, which makes **every** `cdk` command that synthesizes the app (`cdk diff`, `cdk synth`, `cdk deploy`) fail, not only the deployment of that stack.

1. Change into the `PoC-woundscan` folder (the repository folder that contains `Backend/`, `IaC/` and `Docs/`).
2. Run:

   ```bash
   python3 Backend/sagemaker/sam/build_model.py
   ```

3. Wait for it to finish. It downloads `config.json`, `preprocessor_config.json` and `model.safetensors` (~375 MB) from Hugging Face into `Backend/sagemaker/sam/build/model/`, then packs them with `code/inference.py` into `Backend/sagemaker/sam/build/model.tar.gz`. It uses only the Python standard library and needs network access.
4. Run the CDK commands from `IaC/` as usual (`cdk diff -c environment=poc`); they no longer fail on the missing artifact.

Notes:

- Run it once per clone. Files already downloaded to `build/model/` are reused, so a second run only repacks the tarball.
- Run it **again after editing `Backend/sagemaker/sam/code/inference.py`**: the handler is packed inside the tarball, so a change is deployed only after the tarball is rebuilt and `AIMLStack` is deployed.
- The script writes next to its own location, and CDK looks for the file at `modelArtifactPath` in `IaC/lib/config/poc.ts` (`Backend/sagemaker/sam/build/model.tar.gz`, resolved from `PoC-woundscan`), so both end up at the same place. Running it from `PoC-woundscan` keeps the command identical to the one in this guide.

### First Deployment

```bash
# 0. From PoC-woundscan: build the SAM model artifact first (see the section above)
python3 Backend/sagemaker/sam/build_model.py

cd IaC
npm install

# 1. Bootstrap CDK in the account/region (once per account/region)
cdk bootstrap aws://962524581373/us-east-1 -c environment=poc

# 2. Review and deploy all stacks (CDK orders them by dependency)
cdk diff   -c environment=poc
cdk deploy --all -c environment=poc
```

Notes:

- `-c environment=poc` is mandatory; the app throws `Environment must be specified` otherwise.
- `cdk.json` runs `npx tsc && npx tsx bin/app.ts`, so a TypeScript error stops synthesis.
- Layer bundling needs a working `python3`/`pip` (override with the `PYTHON` environment variable) or Docker.
- Creating the guardrail and invoking the narration models requires the Bedrock access described in the prerequisites.

### Deploying Changes

| Change | Command |
|--------|---------|
| Lambda code (`Backend/lambdas/**`, `woundlib`) | `cdk deploy ComputeStack -c environment=poc` (layer and function assets are re-hashed automatically) |
| State machine definition | `cdk deploy StepFunctionsStack -c environment=poc` |
| Guardrail wording | Edit `bedrock.ts`, add a new `CfnGuardrailVersion` (v3) and point `guardrailVersion` to it; `cdk deploy AIMLStack -c environment=poc` |
| Narration models | Edit `ai.narration.modelIds` in `poc.ts`; deploy `ComputeStack` |
| SAM handler or model | Edit `inference.py`, re-run `python3 Backend/sagemaker/sam/build_model.py` from `PoC-woundscan`, then `cdk deploy AIMLStack -c environment=poc` |
| Hard-coded names in `api_handler` / `upload_coordinator` | Edit the constants and deploy `ComputeStack` |

### Operating the Environment

```bash
export AWS_PROFILE=wound-scan-poc AWS_DEFAULT_REGION=us-east-1
SCAN_ID=<scanId>

# Scan record
aws dynamodb get-item --table-name wound-scan-poc-session-schema \
  --key "{\"id\":{\"S\":\"$SCAN_ID\"}}"

# Workflow execution and failing step
aws stepfunctions describe-execution \
  --execution-arn arn:aws:states:us-east-1:962524581373:execution:wound-scan-poc-workflow:scan-$SCAN_ID
aws stepfunctions get-execution-history --max-results 50 --reverse-order \
  --execution-arn arn:aws:states:us-east-1:962524581373:execution:wound-scan-poc-workflow:scan-$SCAN_ID

# Live logs for a step
aws logs tail /aws/lambda/segmentlambda-poc --follow

# Files received for a scan (expect 5 per frame: 25 for a burst, 60 for the app's 12-frame sweep)
aws s3 ls s3://wound-scan-poc-assets-962524581373-us-east-1-an/scans/$SCAN_ID/frames/

# Dead-letter queue depth
aws sqs get-queue-attributes --attribute-names ApproximateNumberOfMessages \
  --queue-url "$(aws sqs get-queue-url --queue-name wound-scan-poc-assets-sqs-dlq --query QueueUrl --output text)"
```

**Re-running a failed or stuck scan.** Start a new execution with a *different* name (the original `scan-<id>` name cannot be reused); `MarkProcessing` resets the status and clears the previous error:

```bash
aws stepfunctions start-execution \
  --state-machine-arn arn:aws:states:us-east-1:962524581373:stateMachine:wound-scan-poc-workflow \
  --name "scan-$SCAN_ID-retry1" \
  --input "{\"scanId\":\"$SCAN_ID\",\"bucket\":\"wound-scan-poc-assets-962524581373-us-east-1-an\",\"prefix\":\"scans/$SCAN_ID/frames/\",\"session\":{}}"
```

**Replaying DLQ messages**: `aws sqs start-message-move-task --source-arn <DLQ_ARN>`.

### iOS App

1. Open `iOS/AlbaceteMedDev.xcodeproj` in Xcode. The project is configured with bundle id `com.albacete.woundscan`, display name `WoundScan-PoC` and a specific development team; select your own signing team if you are not a member of it.
2. Check `AppConstants.Capture.mode` (`.sweep` by default) and `AppConstants.Guidance` (distance window 25-40 cm, `enforce = true`). Set `AppConstants.API.baseURL` in `Sources/Constants/AppConstants.swift` if the API URL differs from the default.
3. Keep `AppConstants.Debug.previewScanId` at `nil`. A non-nil value jumps straight to the results of that scan, and the results screen then always shows it instead of the scan just captured.
4. Run on a LiDAR device; grant camera access when prompted.

### Destroying the Environment

```bash
cd IaC
cdk destroy --all -c environment=poc
```

> **Warning**: Buckets (with all objects), log groups, and the DynamoDB table are configured for deletion, so all scan data is lost. Guardrail version 2 is the only resource configured to be retained. Export anything needed first.

---

## Post-Deployment: Validation with Synthetic Scans

After deploying, verify the whole chain with a synthetic wound phantom whose true dimensions are known. Run the commands from `Backend/tests` (the scripts import `woundlib` from the repository).

### Step 1: Generate a capture bundle

```bash
cd Backend/tests
python3 -m pip install numpy==2.5.4 pillow==12.3.0 boto3 pytest
python3 synthetic.py /tmp/bundle --preset ellipse-42x29x6
```

Presets (length x width x depth in mm): `ellipse-42x29x6` (42.3 x 28.7 x 6.2, tilted 8 degrees), `round-30x30x4`, `long-60x20x3`. The bundle contains the 25 upload files plus `ground_truth.json`. Sweep bundles are generated from Python with `synthetic.make_sweep_bundle(out_dir, length, width, depth, ...)`; the command-line script only writes burst bundles.

### Step 2: Run the offline checks (no AWS)

```bash
python3 -m pytest -q                       # full suite
python3 local_run.py /tmp/bundle /tmp/out  # five steps against a fake S3, prints error vs. ground truth
```

### Step 3: Run end to end against the deployed API

```bash
python3 e2e_api.py /tmp/bundle             # uses the default API URL; override with --api
```

The script performs `POST /scans`, uploads the files, polls `/status` every 5 s (default timeout 900 s), calls `/results`, and downloads both diagrams. Expected: `GET /results -> 200` and measurements within the tolerances listed under [Offline Test Suite](#offline-test-suite). The first scan after a quiet period is slower because of the SageMaker cold start.

> The synthetic bundle uses a red wound colour so the local fake SAM can threshold it. The deployed SAM endpoint segments the same image; `meta.segmentation` should be `sam_vit_b_located` or `sam_vit_b`. A value of `depth_fallback` means SAM was unavailable or returned no plausible mask. A synthetic bundle has no surrounding plate, so it can legitimately fail a segmentation quality gate on the deployed pipeline; compare with `local_run.py`.

### Step 4 (optional): Inspect SAM behaviour on photos

`sam_demo.py` and `sam_gray_sets.py` call the deployed endpoint with the SAM prompt and mask-selection logic of the centre-prompt path and render contact sheets; on plain photos, which have no depth or scale, measurements are reported in pixels of the 1024-px analysis image. They do not run the wound locator. To reproduce a real scan end to end, sync it from S3 and use `replay_local.py`.

### Troubleshooting

| Symptom | Likely cause | Resolution |
|---------|--------------|------------|
| `cdk diff`, `cdk synth` or `cdk deploy` fails with `SAM model artifact not found` | `model.tar.gz` is not versioned and has not been built on this machine | From `PoC-woundscan`, run `python3 Backend/sagemaker/sam/build_model.py`, then repeat the CDK command |
| `Environment must be specified` | Missing context | Add `-c environment=poc` |
| Layer bundling error | No local `python3`/`pip`, no network, no Docker | Install them or set `PYTHON`; otherwise start Docker |
| Scan stays `UPLOADING` | Fewer than 5 x `frameCount` files uploaded (25 for a burst, 60 for the app's sweep), presigned URLs older than 1 h, or S3 events not reaching SQS | `aws s3 ls` the frames prefix; check coordinator logs and DLQ |
| `FAILED`: `No readable RGB frames in the capture bundle` | Frames missing or corrupt | Inspect uploaded `frame_*_rgb.jpg` |
| `FAILED`: `No frame has usable LiDAR depth in the centre of the image` | Under 30 % valid depth in the image centre (too close, under 5 cm, too far, over 3 m, or reflective/dark surface) | Rescan with the wound centred and the device within the valid depth range (0.05-3.0 m) |
| `FAILED`: `Segmentation failed: no wound region found at the image centre (...)` | SAM returned nothing plausible and the fallback was refused | Centre the wound; check the SAM error in `segment.json` |
| `FAILED`: `Segmentation produced an implausible wound size (x% of the frame). Centre the wound in the frame and rescan.` | Mask under 0.05 % or over 50 % of the frame | Reframe; the wound must fill a reasonable part of the view |
| `FAILED`: `Could not confirm the wound outline: segmentation and the wound locator disagree.` | The locator found a region but no SAM mask matched it (glare, texture, several candidates) | Rescan with even lighting and no glare; replay with `replay_local.py` and inspect `segment.json` (`locator`) |
| `FAILED`: `The segmented region touches the image edge...` / `Could not separate the wound from the surface around it.` / `The segmented region is too irregular...` | A segmentation quality gate rejected the mask | Centre the wound with margin on all sides; check `overlay.jpg` in the state bucket |
| `FAILED`: `Measured length ... is implausible for a single wound (limit 150.0 mm)` | The segmentation picked the background | Rescan with the wound centred |
| `FAILED`: `Measurement failed: ...` or `Measurement <field> is zero` | Too few valid depth samples or degenerate region | Rescan; review `quality` fields |
| `FAILED`: `NARRATE failed: Narration failed: every model attempt and the template were rejected` | Model access not enabled, or guardrail/version problem | Check Bedrock model access in `us-east-1`, guardrail version and `narrate.json` attempts |
| SEGMENT times out or errors | SageMaker cold start or endpoint not `InService` | `aws sagemaker describe-endpoint`; check `/aws/sagemaker/Endpoints/wound-scan-poc-sam-endpoint` |
| `POST /scans` returns 500 | Body is not valid JSON | Send a JSON object |
| Sweep scan stays `UPLOADING` | Fewer than 5 x announced `frameCount` files uploaded (up to 200 for 40 frames) | Count the objects under `scans/<scanId>/`; the coordinator compares with the stored `session.frameCount` |
| `meta.quality.depthSource` is `lidar` on a sweep | Stereo skipped: camera moved less than 8 mm, fewer than 2 usable views, poses missing from `preprocess.json`, or the result was rejected as implausible | Read `meta.quality.multiview` for the reason; replay with `replay_local.py` |
| COMPUTE times out on a sweep | Multi-view stereo on many frames near the 300 s limit | Reduce `frameCount`, or raise the COMPUTE timeout in `poc.ts` |
| `FAILED`: narration rejected with a missing value | `volume_ml` absent from the measurements passed to NARRATE (the local check requires all six values) | Check `measurements.json` and the COMPUTE step output |
| iOS shows "Processing is taking longer than expected" | App stops polling after 60 attempts x 3 s (3 minutes), while the workflow may run up to 900 s | Re-check status with the API; see [Known Limitations](#known-limitations) |
| Messages in the DLQ | Coordinator failed 3 times (for example `StartExecution` denied) | Read coordinator logs, fix the cause, then redrive the DLQ |

---

## Known Limitations

This is a proof of concept. The items below describe the implemented behaviour; none are hidden by configuration.

### Security and access

| # | Limitation |
|---|------------|
| 1 | **The API has no authentication or authorization** and CORS allows any origin. Anyone who knows the URL can create scans; anyone who knows a `scanId` (UUID v4) can read its status, measurements, narration and diagram URLs. Not suitable for real patient data. |
| 2 | Presigned URLs do not constrain object size or content type, and the assets bucket CORS rule allows `PUT` from any origin. URLs are valid for 1 hour. |
| 3 | The Lambda role for NARRATE grants `bedrock:InvokeModel` and `bedrock:ApplyGuardrail` on `*`. |
| 4 | The state machine logs at level `ALL` with execution data, so scan IDs and the client `session` payload are written to CloudWatch Logs. |
| 5 | KMS key rotation is not enabled (CDK default). |
| 6 | The `session` object is stored exactly as received, with no schema validation, size limit, or user/patient identity. |

### Configuration and deployment

| # | Limitation |
|---|------------|
| 7 | Account, region, table name, bucket name and state machine ARN are **hard-coded** in `api_handler/index.py` and `upload_coordinator/index.py`; the API URL is hard-coded in the iOS app and `e2e_api.py`. Moving to another account, region or environment requires code edits. |
| 8 | Only one environment (`poc`) exists; there is no CI/CD pipeline. |
| 9 | The SAM model artifact is built by hand on the deployer's machine (~375 MB download from Hugging Face) and is not versioned in the repository. The SageMaker log group is referenced, not created. |
| 10 | `IaC/test/ia_c.test.ts` is a commented-out placeholder; there are no infrastructure tests. Unused leftovers remain in the code and config (`stepFunctions.sageMaker`, `layerEnabled`, `StepFunctionsExecutionRole`). |

### Data lifecycle

| # | Limitation |
|---|------------|
| 11 | There is no retention policy: no S3 lifecycle rules (buckets are versioned), no DynamoDB TTL, and no point-in-time recovery. Frames, intermediates and results accumulate. |
| 12 | A scan with fewer uploaded files than announced stays `UPLOADING` indefinitely; nothing expires or cleans it. |
| 13 | Buckets, the table and log groups are removed (with their contents) by `cdk destroy`. |
| 14 | There is no API to list or delete scans and no link between a scan and a patient or user. |

### Measurement and AI

| # | Limitation |
|---|------------|
| 15 | **The wound must be on a recognisable surface and roughly centred.** SEGMENT first locates a "container" (plate or skin region: compact, solid, 2 %-60 % of the frame, not touching the border) and then the most salient region on it. Scans without such a surface fall back to the centre-point prompt, and multiple wounds or wounds near the frame edge are mis-segmented or rejected with a "centre the wound and rescan" message. The current iOS capture screen has no on-screen aiming reticle (the backend comments assume one). |
| 16 | The locator and the quality gates are **heuristics with hand-set thresholds** (see [Pipeline constants](#pipeline-constants)), developed against phantom plates and a small set of captured scans. Their behaviour on real wounds, varied skin tones, lighting and body sites has not been characterised, and they can reject valid scans (for example colour-poor wounds, which fail the minimum colour-difference test) or accept a wrong region. When SAM and the locator disagree the scan fails rather than falling back. |
| 17 | **No automated test covers the locator, the second SAM pass, the containing-mask growth rule or the segmentation quality gates.** The offline suite uses synthetic phantoms with no surrounding plate and a fake SAM, so SEGMENT takes the centre-prompt path; that logic is verified only by replaying real scans (`replay_local.py`). The synthetic sweep test does exercise multi-view stereo, but only on synthetic data. |
| 18 | Scale depends on LiDAR depth. The repository includes `fiducial_scale_check.py` because LiDAR scale error inflates every length and width (areas by its square), but it works only on phantom plates with fiducial dots and **no correction is applied in the pipeline**; real wounds carry no fiducials. |
| 19 | SAM ViT-B is a general-purpose model, not trained on wounds. Accuracy is validated only on three synthetic phantoms (length/width 1.0 mm, depth 0.5 mm, areas 5 %) and on photo demos measured in pixels. **There is no clinical validation**, and the output is labelled informational, not a diagnosis. |
| 20 | Only the single best frame is segmented and measured. Burst captures use the other frames only for frame selection, so depth is LiDAR-only at ARKit resolution (256x192) and small depths are noisy. Sweep captures (the app's current mode) additionally use the other frames for multi-view depth refinement (see [Volume and multi-view depth](#volume-and-multi-view-depth)). |
| 21 | The reference plane assumes locally flat skin. Strongly curved surfaces (heel, limb, joint) bias length, area and depth. Depth is the 99th-percentile recess, which depends on the plane fit. |
| 22 | The peri-wound ring can be clipped by the frame edge or by invalid depth. `quality.ring_coverage` records this, but the iOS app does not show it. |
| 23 | Depth is valid only between 0.05 m and 3.0 m, and at least 30 % of the image centre must have valid depth. |
| 24 | The depth-based fallback is conservative (flat surroundings, plane RMSE at most 1.5 mm, area at most 12 %); when the scene does not meet these conditions it fails the scan rather than producing a result. |
| 25 | Depth-to-RGB registration assumes both cover the same field of view (pure scaling). Device orientation is recorded but not used. |

### Narration

| # | Limitation |
|---|------------|
| 26 | Claude is not available on this account; narration depends on `gpt-oss-120b` and Llama 3.3 70B. If both fail, a fixed template is used (`narrationSource = template`). |
| 27 | English only. The local banned-word filter is strict (it also rejects words such as "normal", "care", "should") and can force retries. |
| 28 | The guardrail v2 was tuned on 25 narrations and 12 probes (see source comment); it has not been tested at larger scale. |

### Performance and operations

| # | Limitation |
|---|------------|
| 29 | SageMaker Serverless cold starts take 30-90 s, with `maxConcurrency` 2 and 6144 MB (the serverless maximum). Throughput is limited to a few concurrent scans. The SAM image-embedding cache lives in each container's memory (4 images), so it speeds up the second SAM call of a scan only when both calls reach the same warm container; after a cold start or a routing change the second call costs as much as the first. |
| 30 | The state machine times out at 900 s. |
| 31 | **No monitoring:** no CloudWatch alarms (including on the DLQ), dashboards or X-Ray tracing are configured. |
| 32 | Single account and region; no disaster-recovery configuration. |

### iOS app

| # | Limitation |
|---|------------|
| 33 | The app polls for 3 minutes (60 attempts x 3 s), enough for a SageMaker cold start but shorter than the 900 s the workflow may take in the worst case (retries plus cold start). The app can then report a timeout although the scan later completes, and the results screen polls with the same limit. |
| 34 | The capture mode is a compile-time constant (`AppConstants.Capture.mode`); the app cannot switch between sweep and burst at run time. |
| 35 | The files (60 for a 12-frame sweep, 25 for a burst) are uploaded up to 6 at a time with no resume or offline queue; a failed upload aborts the scan and leaves it `UPLOADING`. |
| 36 | LiDAR-equipped iPhones only (checked at runtime, no longer declared in `UIRequiredDeviceCapabilities`), iOS 16.0+, portrait only. |
| 37 | The product is not validated or cleared as a medical device. The app and diagrams state that the numbers are informational only. |

### Volume and multi-view depth

| # | Limitation |
|---|------------|
| 38 | `volume_ml` is an **estimate**, flagged `isEstimate: true`. Its thresholds (7 mm depth, 80 % of the wound with depth) come from about 20 phantom scans, not from clinical data. For depths under 7 mm and LiDAR-only depth, volume is most likely underestimated (`confidence: low`). |
| 39 | The sweep depends on the operator: a smooth ~8 cm sideways slide with the wound kept in the circle. The app rejects a sweep under 4 cm; between 4 and 8 cm, or with fast motion, it is accepted but stereo may be skipped or less reliable (the backend needs 8-150 mm of baseline). |
| 43 | The capture-guidance window (25-40 cm) is marked in the source as **provisional**: it rests on phantom tests in which LiDAR read about 1.3x too far at 15 cm, and on plate scans that measured well at 25-28 cm. Tilt is deliberately not enforced because a correct, perpendicular capture of a vertical surface reads 70-90 degrees. |
| 44 | The scan counter in the results header is stored only on the device (`UserDefaults`) and is unrelated to the `scanId`. |
| 40 | Multi-view stereo needs frames 8-150 mm apart with enough texture and a flat surround to calibrate scale against LiDAR (at most 25 % rescale). If fewer than two usable views exist, or the result is implausible (depth over 0.8x the wound width), LiDAR depth is kept, recorded in `meta.quality.multiview`. |
| 41 | The stereo refinement has been validated only on synthetic sweeps and phantom plates, never on real wounds. It increases COMPUTE time and memory (300 s / 4096 MB), and can be disabled with the `MULTIVIEW_DEPTH=0` Lambda environment variable. |
| 42 | The containing-mask "rim rule" in SEGMENT is implemented but disabled (`RIM_RULE_ENABLED = False`) pending client confirmation of how a raised wound edge should be measured. |
