# Nexus API request-count experiment

These are deterministic provider-fixture measurements for 100 synthetic mods, not a population
average or a live Nexus benchmark. No real API key, user database, mod download, or Nexus quota is
used. HTTP request counts do not establish Nexus quota charges: GraphQL complexity and provider
quota accounting have not been measured.

## Reproduction

Build the development image with `./docker/run.sh build`, then run:

```bash
./docker/run.sh exec python docker/scenarios/benchmark_nexus_usage.py \
  --baseline 145f08ddf90410c64ca359227215a4c5681e24c7 \
  --current 0ec98811778a0d305e0d7becd2e3c1e432ac2aed \
  --trials 3 --output benchmarks/nexus-usage.json
```

The driver extracts each revision's production `src/` into disposable container storage. Each
profile/trial runs in a fresh process with disposable XDG directories, its own SQLite DB,
deterministic UUID generation and `PYTHONHASHSEED=0`. Both revisions use the same fixtures and
installed dependency environment. Requests are intercepted at `requests.Session.send`, below
production retry, fallback and request-coalescing logic. Unexpected hosts and endpoints fail closed.
Responses contain fixed healthy quota headers; this experiment does not exercise low-quota pacing or
transient failures. Any requests resulting from retries would pass through the same counter. Archive
traffic is counted separately; cover URLs are empty, so there is no image traffic.

## Workloads and acceptance gates

- **Cold initial downloads:** `NxmService.handle_nxm_url` for 100 explicit file IDs, with automatic
  requirements enabled and complete metadata ingestion. Includes one initial account validation,
  category discovery, file resolution, metadata, link generation, archive publication and
  asynchronous requirements completion. The executor is drained before counting. This path fetches
  requirements individually; batch requirements sync is a separate operation and its savings are not
  attributed to downloads here.
- **Cached manual checks:** the worker used by the manual Check for Updates action,
  `UpdateCheckController._run_update_check`, including status checks, category refresh and API-limit
  logging. Each changed fraction starts from the same initial DB snapshot. Fractions are 0%, 10% and
  100% of mods receiving a new file and update edge. Smart age, unstaged and older-version skipping
  are disabled, so all 100 mods are checked. UI notifications and local activity presentation are
  replaced by inert consumers; API and persistence functions execute unchanged. Account/quota state
  stays warm between the three checks, matching sequential checks in one session.
- **Cached direct update downloads:** the in-app update action's backend, `ModManager.download_mod`,
  after the 100%-changed check. All 100 mods receive the exact target selected by their persisted
  update chain. The real download manager validates destinations, streams synthetic ZIP bytes and
  publishes all 100 archives. This path requests links directly and does not fetch requirements
  automatically. The browser/NXM round trip, external browser traffic, dependency archive downloads
  and installation are outside this profile.

Every successful trial asserts complete persisted metadata fields, file identities and counts,
retained historical update edges, exact update-chain targets, requirement and DLC counts and
identities, external-tool URLs, and byte-identical published archives. Empty requirements must be
marked synced. The history profile retains old and alternate-component files; history is never
filtered out to lower request counts. This does not simulate a user's pinned-version configuration
or test legacy HTML-only requirements.

## Library profiles

Each profile has 100 distinct Nexus mod identities in one synthetic game:

| Profile | Requirement distribution | File layout |
| --- | --- | --- |
| empty | 100% empty GraphQL and v3 requirements | One active file/version |
| requirements | 100% GraphQL Nexus dependency, external tool and DLC | One active file/version |
| mixed | 25% empty, 50% GraphQL requirements, 25% v3-only dependency and DLC | One active file/version |
| history | Same requirements mix as mixed | Historical and alternate-component v1 files and update edges; two active v3 files, each with a current and archived version |

The zero-requirement profiles keep v3 fallback enabled. Ordinary GraphQL requirements include an
internal dependency, an external reference and a DLC. Legacy-widget mode is false in both revisions.
The baseline supports HTML scraping, which this branch removes; these fixtures do not claim
information equivalence for HTML-only data.

## Results

Raw endpoint totals are retained locally in ignored `benchmarks/nexus-usage.json` and can be
regenerated with the command above. Aggregate means use equal weights for all four library profiles.
Check means additionally weight the three changed fractions equally. The percentage reduction is
`(baseline - current) / baseline`, applied to weighted request totals, not averaged percentages.
Calls per mod divide by 100 library mods (all 100 receive an update in the update-download profile).

| Workflow (weighted mean per 100 mods) | Baseline | Current | Calls/mod, baseline → current | Saved | Reduction |
| --- | ---: | ---: | ---: | ---: | ---: |
| Cold initial downloads | 578 | 577 | 5.7800 → 5.7700 | 1 | 0.17% |
| Cached manual checks | 155.83 | 116.83 | 1.5583 → 1.1683 | 39 | 25.03% |
| Direct downloads of 100 updates | 100 | 100 | 1.0000 → 1.0000 | 0 | 0.00% |

All three repeats had identical counts within each revision/profile/workflow (observed range zero).
There were 24 fresh profile trials: four profiles × two revisions × three repeats. Each trial
exercises five workflow variants. All information-preservation acceptance assertions passed. The
ignored raw results contain endpoint counts for all 120 workflow observations.

### Cold initial downloads

| Profile | Baseline | Current | Calls/mod, baseline → current | Saved | Reduction |
| --- | ---: | ---: | ---: | ---: | ---: |
| empty | 703 | 702 | 7.03 → 7.02 | 1 | 0.14% |
| requirements | 403 | 402 | 4.03 → 4.02 | 1 | 0.25% |
| mixed | 553 | 552 | 5.53 → 5.52 | 1 | 0.18% |
| history | 653 | 652 | 6.53 → 6.52 | 1 | 0.15% |

The saving is one numeric game-ID discovery request per library. Per-download NXM requirements reads
remain individual; no bulk-sync saving is attributed to this path. Zero-requirement fallbacks still
make all required v3 file/version/dependency reads.

### Cached manual checks

| Profile | Changed mods | Baseline | Current | Calls/mod, baseline → current | Saved | Reduction |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| empty | 0% | 104 | 103 | 1.04 → 1.03 | 1 | 0.96% |
| empty | 10% | 113 | 110 | 1.13 → 1.10 | 3 | 2.65% |
| empty | 100% | 203 | 127 | 2.03 → 1.27 | 76 | 37.44% |
| requirements | 0% | 104 | 103 | 1.04 → 1.03 | 1 | 0.96% |
| requirements | 10% | 113 | 110 | 1.13 → 1.10 | 3 | 2.65% |
| requirements | 100% | 203 | 127 | 2.03 → 1.27 | 76 | 37.44% |
| mixed | 0% | 104 | 103 | 1.04 → 1.03 | 1 | 0.96% |
| mixed | 10% | 113 | 110 | 1.13 → 1.10 | 3 | 2.65% |
| mixed | 100% | 203 | 127 | 2.03 → 1.27 | 76 | 37.44% |
| history | 0% | 204 | 128 | 2.04 → 1.28 | 76 | 37.25% |
| history | 10% | 203 | 127 | 2.03 → 1.27 | 76 | 37.44% |
| history | 100% | 203 | 127 | 2.03 → 1.27 | 76 | 37.44% |

The history profile refreshes metadata even with no newly changed mods because existing update edges
satisfy the production refresh heuristic. That explains its larger savings in the unchanged case.
For a fully changed library, metadata requests fall from 100 REST reads to 25 GraphQL reads; numeric
game-ID reuse saves one additional call. With 10% changed mods in the ordinary profiles, the
deterministic grouping uses two GraphQL reads and six individual REST reads, rather than ten REST
reads.

### Direct update downloads

| Profile | Updated mods | Baseline | Current | Calls/mod, baseline → current | Saved | Reduction |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| All four profiles (each) | 100 | 100 | 100 | 1.00 → 1.00 | 0 | 0.00% |

Each download still requires one link request. Every profile publishes 100 initial archives and 100
update archives in each trial. Archive traffic is excluded from the API totals; update checks have
no archive traffic. No retries occurred in these healthy response trials. GitHub and Thunderstore
savings are outside this Nexus experiment.

The recorded run used Python 3.14.11 and the rebuilt development image
`sha256:b0543dfe5db785a4f2ef1e4248af9638d22d1b2a1d4cc6194383a880788fff62`. The download manager's
concurrency limit is 100 for this counting experiment; no download latency or default
queue-throughput claim is made. The raw output includes the harness SHA-256, exact source revisions
and per-trial acceptance status.

## Validation

On 2026-12-20, after completing the development simulator's file snapshot fields:

- `just qa --compact`: six check groups passed; 5,738 application tests passed.
- `just qa-docker`: four check groups passed; 571 Docker harness tests passed.
- The focused changed fixture tests and existing scenario lifecycle test passed (six tests).
- Markdown lint and formatting passed with `rumdl check` and `rumdl fmt --check`.

The simulator change represents unavailable upload dates explicitly and resolves update filenames
from catalog revisions. It does not relax production validation. The counting harness disables the
application's fake API delegate and runs the recorded revisions' production Nexus client against the
instrumented transport instead.
