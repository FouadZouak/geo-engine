# PoC report — 2026-12-06

Questions from `23_PROOF_OF_CONCEPT_PLAN.md`. Measured in a cloud container: 4 vCPU Intel Xeon
2.3 GHz (AVX-512, AMX), 15 GB RAM, no GPU, PostgreSQL 16 + PostGIS 3.4. Overture release
2026-11-18.0; Microsoft footprints release 2026-02-03; Google Open Buildings v3.
Raw outputs: `evaluation.json`, `bench_vector_dubai_100km2.json`, `bench_unet_cpu_4vcpu.json`.

## Summary

| # | Question | Result | Verdict |
|---|---|---|---|
| A7 | Microsoft footprints cover the UAE? | Yes: 25 zoom-9 tiles for the UAE, 341 for Algeria. Google Open Buildings: **no UAE** (Dubai cell 404), Algeria yes | Pass |
| Q1 | Open footprints good enough for territories? | **The open layers disagree strongly** (below). Without hand-labelled imagery we cannot say which is right | **Not decided — needs imagery** |
| Q2 | Licence domains hold? | 0 mismatches; trigger refuses a wrong domain (tested); 0 Overture places dropped for licence | Pass |
| Q3 | CPU VPS fast enough? | 100 km² Dubai: ingest 27 s, analysis 0.8 s (target < 5 min). U-Net CPU: 8.8 tiles/s | Pass |
| Q4 | Fine-tuned U-Net beats open data? | Not run: no licensed imagery | Pending (D7) |
| Q5 | API + MCP shapes work? | REST flow, tiles, export, validation, tenant isolation: 26 tests pass. MCP tools called from a real MCP client | Pass (LeadGen integration not yet done) |
| Q6 | Territories useful to sales? | Map workspace ready; needs DRC sales feedback | Pending |

## Q1 — footprint layers compared

Reference = Overture buildings whose primary source is OpenStreetMap. OSM is **not ground truth**:
this measures agreement between layers. Match = IoU ≥ 0.5, one-to-one.

| Area | Layer | Buildings | vs OSM buildings | F1 | F1 after removing offset | Offset (m) | Coverage recall* |
|---|---|---|---|---|---|---|---|
| Dubai 11.7 km² | Microsoft | 2,374 | 4,656 | 0.06 | 0.35 | 1.3 E, **9.7 N** | 0.51 → 0.66 |
| Abu Dhabi 6.7 km² | Microsoft | 4,227 | 5,973 | 0.23 | 0.40 | 0.1 E, 3.3 N | 0.65 → 0.73 |
| Algiers 8.7 km² | Microsoft | 4,629 | 6,700 | 0.16 | 0.17 | < 1 | 0.67 |
| Algiers 8.7 km² | Google OB | 12,549 | 6,700 | 0.06 | 0.08 | 0.7 W, 1.8 S | 0.58 → 0.63 |
| Dubai 100 km² | Microsoft | 17,749 | 38,184 | — | — | — | — |

\* share of OSM buildings at least half covered by the other layer.

What this shows:
1. **Building counts depend on the source by a factor of 2–3.** In Dubai, Microsoft has about half the
   OSM count. In Algiers, Google has 2.7× Microsoft. A territory "with 400 buildings" means different
   things per source.
2. **Dubai has a ~10 m north–south offset** between Microsoft and OSM. 8.6% of Microsoft buildings in
   the pilot area are crossed by an OSM road, against 0% for OSM buildings. That points to a
   Microsoft misregistration, but OSM roads are not independent of OSM buildings: **only imagery can settle it.**
3. **Large buildings agree, small ones do not.** Coverage of ≥ 500 m² buildings is 78–96%; for
   < 100 m² buildings it is 31–56%. Annexes, sheds and attached houses (Algiers) are split or merged
   differently by each layer.
4. Even after removing the offset, per-building agreement stays low (F1 ≤ 0.40). Open data alone is
   fine for **area-level** statistics and territories by floor area, but not for **building-level
   counts** sold as facts.

Consequence: the imagery step (decision D7) is needed earlier than planned, to build the hand-labelled
reference and decide which layer to trust per city. Meanwhile the engine should show the source next
to every count (it does) and offer "floor area" balancing, which is less sensitive to split/merge
differences.

## Q3 — performance

| Measure | Value |
|---|---|
| Ingest 100 km² Dubai (Microsoft 17.9 k + Overture 40.7 k buildings, 18.3 k places, 23.9 k roads) | 26.7 s |
| AOI statistics, 100 km² | 0.6 s |
| 10 balanced territories over 17.7 k buildings | 0.16 s (max deviation from mean < 0.1%) |
| U-Net ResNet34, 512² RGB, ONNX Runtime fp32, 4 threads, batch 4 | **8.85 tiles/s** |
| Same, converted (× 0.6 efficiency, 25% overlap) | ≈ 705 km²/h at 0.5 m; ≈ 253 km²/h at 0.3 m |
| Same with int8 dynamic quantisation | 0.95 tiles/s (**9× slower** — use static quantisation or fp32) |

The U-Net figure is model-only. Reading imagery, stitching and vectorising are not included. It is 1.6–11×
higher than the planning estimates (64–450 km²/h on 8 cores). This CPU has AMX/AVX-512 units that a
low-cost VPS may lack: **repeat `bench/unet_cpu.py` on the chosen VPS before sizing.** A whole Dubai urban
area (≈ 1,500 km² at 0.5 m) would be about 2 h of model time on this 4-vCPU machine.

## Any place in the world, without buying imagery (added 2026-12-06)

Decision: no imagery purchase. Areas are drawn anywhere; open data is loaded on demand.

| Area (new) | Microsoft | Google OB | Overture (ODbL) | Places | Default layer | First load |
|---|---|---|---|---|---|---|
| Nairobi Kilimani, 3.6 km² | 2,781 | 5,714 | 4,982 | 2,173 | Google | 218 s (Google cell file downloaded once) |
| Lyon Part-Dieu, 1.8 km² | 262 | 0 (not covered) | 1,682 | 4,727 | Microsoft | 25 s |
| Nairobi, rectangle drawn in the UI, 2.0 km² | 1,461 | 3,225 | 2,765 | 999 | Google | 95 s |

Lyon shows the main limit: in some cities the permissive layers miss most buildings (262 against
1,682). The workspace now warns when the best permissive layer has less than half the Overture
count. Without imagery, Q1 is answered per area by comparing layers, not against ground truth.

## What was built

PostGIS schema with licence guard, three ingest adapters, statistics, territories, validation with
history, evaluation, REST API with API keys and scopes, vector tiles, ZIP export with attribution,
MCP server (5 read tools), map workspace, Docker files, 26 automated tests.

## Next steps

1. ~~Buy imagery~~ — dropped: no purchase. Imagery stays an optional bring-your-own tier.
2. Use the layer comparison per area (`evaluate`) and the coverage warning to choose the layer.
3. Run the CPU benchmark on the target VPS; deploy; connect LeadGen v2 through the API.
4. Collect DRC sales feedback on territories (Q6).
