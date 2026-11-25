# The OTel collector image ships without an SBOM, and its pin has two names

**Found:** 2026-11-25, cutting v0.15.19 (the collector landed in #199)
**Status:** Open. No host runs the collector yet — it sits behind the `bifrost` profile and has not been deployed — so nothing in service is missing a bill of materials. The gap is in the release asset set and the pin inventory.

## What is wrong

`compose/group_vars/all.yml` pins the collector:

```yaml
otel_collector_image_tag: "0.115.1"
otel_collector_image_digest: "sha256:d2da12c4..."
otel_collector_image: "otel/opentelemetry-collector-contrib:{{ tag }}@{{ digest }}"
```

Two problems follow.

1. **No `sbom/otel-collector.cdx.json`.** Every other image pin in the stack has a committed CycloneDX snapshot under `sbom/`, and `scripts/release.sh` attaches `sbom/*.cdx.json` to both hosts' releases. v0.15.19 carries nine SBOMs and eleven images. Nothing fails when one is missing: `scripts/sbom.sh` walks whatever the inventory returns, so an image added without running it silently ships without a bill of materials.
2. **The inventory lists the pin twice**, as `otel_collector` (from the group var) and `otel-collector` (from the compose service that interpolates it). The other services appear once. A reader of `cove --sbom` cannot tell whether these are one image or two, and an SBOM keyed by either name covers only one of the two rows.

## Required state

- One inventory row per image, so the SBOM name and the pin row agree.
- `sbom/otel-collector.cdx.json` committed at the pin, produced by `scripts/sbom.sh otel-collector` with trivy and the image pulled locally.
- A test that fails when an image-kind pin has no matching `sbom/<name>.cdx.json`, so the next added service cannot repeat this. Bases built from Dockerfiles stay exempt, matching `scripts/sbom.sh`.

## Why it is deferred

Deploying the collector is a separate, open decision (`dec_fkt1fro8lurb`). Doing the SBOM work now would cut another release within minutes of v0.15.19 for an asset no host consumes, and the release that activates the collector can carry both the SBOM and the deploy evidence together. If the collector is approved, this note is the first item in that work.
