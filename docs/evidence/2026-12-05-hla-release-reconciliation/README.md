# HLA release reconciliation, 2026-12-05

Canonical HLA main was `4097261ed5865a935be41df0e8ba013f12b0d48c` after fetch.
The two archived descriptors were still new in LaneCtl's local projection,
but their authoritative Work items were accepted and their landing commits
were ancestors of that main. Preserve the original descriptor and acceptance
bytes outside the runnable backlog rather than rebasing accepted work.

| Release | Work | Owner decision | Landing |
| --- | --- | --- | --- |
| hla-currency-separate-totals | homelab-analytics#2915 | 495, accepted | HLA #89, ace5afe |
| hla-domain-cards | homelab-analytics#1590 | 496, accepted | HLA #90, b3fb3d7 |

Seven other stale descriptors are not accepted and must not be rebased
mechanically. Their frozen inputs and previous failures need requalification
against canonical HLA main before a new release revision is made runnable.

| Release | Work / local state | Required next action |
| --- | --- | --- |
| hla-attention-client-boundary | HLA#1593 prerequisite; parked | Reconcile prior attempts, API contract and frozen inputs with current base. |
| hla-attention-records | HLA#1593; ready (planner hold in title) | Preserve hold; reconcile with r4 before any new runnable revision. |
| hla-attention-records-r4 | HLA#1593; ready | Compare to earlier hold and select one qualified successor. |
| hla-attention-ui | HLA#1593; parked | Qualify after the record boundary; preserve existing failures. |
| hla-onboarding-expand | HLA#2904 blocked; parked | Recheck product intent and base acceptance. |
| hla-overview-priority | HLA#2908 blocked; parked | Recheck ordering contract after domain-card and horizon changes. |
| hla-source-row-upload | HLA#1587 blocked; parked | Requalify frozen upload/identity and freshness acceptance. |

These observations do not reopen the accepted Work35 cutover or authorize
unblocking, resetting historical attempts, or running workers against old bases.
