# The OTel collector image ships without an SBOM, and its pin has two names

**Found:** 2026-11-25, cutting v0.15.19 (the collector landed in #199)
**Status:** **Resolved 2026-12-15.** The inventory folds the two collector rows into one (`otel-collector`, group-vars digest, 18 rows and 13 distinct image refs), all four missing snapshots are committed (`otel-collector` 846 components, `bifrost` 251, `secrets-guard` 71, `bifrost-dns` 19), and `test_every_image_pin_has_a_cyclonedx_snapshot` fails the unit tier when an image pin has no snapshot. A second guard, `test_every_snapshot_was_generated_from_the_pinned_ref`, caught two snapshots that were present but stale — `vault.cdx.json` described Vault 1.20 after the OpenBao migration, `forgejo.cdx.json` described tag `15` against a `15.0.11` pin — and both were regenerated in the same change. The history below is kept as written.
**Live exposure until then:** the collector was deployed on 2026-12-09 and had been exporting since (86 MB in `spans.jsonl` plus one rotated archive by 2026-12-15), so an image in service had no bill of materials in the release asset set.
**Corrected 2026-12-15:** the claim below that "every other image pin has a committed CycloneDX snapshot" was never true. Measured against the inventory that day, four image pins lack one — `otel_collector`, `bifrost`, `bifrost-dns`, `secrets-guard` — out of fourteen image-kind pins and nine committed SBOMs. The duplicate-name row below is real and still present. Anything that walks `sbom/` and assumes one file per image is wrong on four counts, not one.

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

No longer deferred on those grounds: the collector is deployed, so the missing BOM is a live gap. What still gated the fix was the release step, because `scripts/release.sh` attaches `sbom/*.cdx.json` to both hosts; the next release carries the four missing SBOMs, the deduplicated inventory row, and the missing-SBOM test together, rather than a second release minutes later.
