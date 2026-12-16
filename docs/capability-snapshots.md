# Managed resources in capability catalogs

Read admission_status() once per response. Pass that snapshot and the execution pool's owner,
model key and requested MiB to akousma.capabilities.reservation(). A managed reservation uses
the larger of its rounded request and its own observed peak. A peak observed for a different
worker does not increase the request. An absent reservation means the owner has no managed
size for this model. It says nothing about physical memory.

The residency field reports fits, reuse, eviction_required, wait, over_budget or unmanaged.
Only owners that can reuse the same loaded worker should set resident. An idle model may be
evicted when work starts. Reading the catalog never evicts a model or creates the heavy lock.
A busy lease affects only callers that require it. Always claim the actual lease and reservation
at execution, even immediately after a successful check.

Owners supply identity, usage, controls and evidence. The capability helper adds the independent
state fields and a reason code with an explanation when unavailable. A null value means unknown
or inapplicable. Check simulated and the evidence scope before treating any result as measured.
