# Appservice LANECTL pilot runtime evidence

Observed on 2026-11-21 and 2026-11-22 on the operator's private cluster. The scheduler
ran the public implementation lane against a Vuoro Work binding scoped to this
repository.

The detailed records are private: job, volume and backup identifiers, cluster
configuration, revisions and probe outputs. Readers of this page cannot check them.

| Check | Observed result |
| --- | --- |
| Anthropic inference | A deployed smoke Job sent one request from OpenCode through the LANECTL gateway to Claude Haiku and returned the expected completed response. |
| Off-node state recovery | An off-node backup was restored to a separate volume. A read-only probe found the pilot governance, 156 events, seven gateway request records and a valid SQLite database. The restored coordination journal contained one matching claim and six recorded owner results. |
| Scoped train deployment | `lanectl deploy run` served the exact checked train at commit `e444afe558ff6bbdfafc6d116670fae49227455b`. HTTP readiness passed. Foreground teardown left zero Deployments, ReplicaSets and Pods. The scoped identity was denied access outside its purpose. [LANECTL #48](https://github.com/bayleafwalker/lanectl/pull/48) |
| Runner replacement | Vuoro refused a second runner process while generation one was fresh. After expiry, LANECTL verified generation two using the same scoped runner identity. Vuoro recorded the predecessor as `replaced-by-holder` and refused its late outcome as `lease-ended`. The replacement reported an outcome and the disposable item and sprint were closed. [LANECTL #49](https://github.com/bayleafwalker/lanectl/pull/49) |
| Scheduled rollout | A scheduled job completed on the recovery image after a normal rollout. Admission reported `items_per_day 1/1`. |
| Projected handoff writer | A disposable Job used the scheduled coordinator's projected identity to submit the checked-train request. Admission rejected an unrelated object. The model gateway container has no writer token mount. |
| Standing owner publisher | The unprivileged owner built disposable checked commit `1fdddbabf2105c0d67c98ca1348e485fdf2a203a`, pushed the image and returned an immutable binding for its digest. The scheduled publisher job succeeded. A fresh owner also recovered the exact existing binding for the historical checked train. [LANECTL #64](https://github.com/bayleafwalker/lanectl/pull/64) |
| Owner-produced preview | A temporary projected identity could read the new fixture binding and create a Deployment in its dedicated preview namespace, and was denied what it did not need. The image passed readiness. Foreground teardown completed, and the temporary namespace, grants and fixture handoff records were removed. |

## Scheduled release on 2026-11-22

- A scheduled job claimed Work #1 and ran candidate
  `hosted-pilot-settlement-receipts-a1` through the gateway using
  `opencode-go/deepseek-v4.1-flash`. Diff policy, fail-on-base and acceptance passed.
- An operator-reviewed correction clarified receipt replay before pending-marker
  refusal. The train passed the required test on exact commit
  `a512c057882a012a4d8489c0ee8a365ad843ee8c`, deployed from its immutable
  binding into the preview namespace, and tore down its preview Deployment.
  [Required CI check](https://github.com/bayleafwalker/lanectl/actions/runs/45030268138/job/137232115065)
- The owner resumed the same train using the reviewed publication path. The
  first publisher attempt held while CI was pending. The standing publisher job
  verified canonical ancestry after the merge at
  `4f74ab06b0277c2f5f5d7fd8eb0febe3268a26ac`. The owner reported the train
  settled. A separate scoped Work read returned `done`, resolution
  `accepted`, terminal decision 4.
  [LANECTL #83](https://github.com/bayleafwalker/lanectl/pull/83)
  [LANECTL #84](https://github.com/bayleafwalker/lanectl/pull/84)

This run establishes the hosted claim-to-outcome path with a reviewed owner
handoff. It fills that part of rung 5. The independent-user pilot, autonomous
class landing and any broader lane-history authority cutover have separate
evidence requirements.
