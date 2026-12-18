# Null-page parents: infer from the first child, probe independent nodes concurrently

## 1. Problem

Production job `job_eddea9571e07` (55-page drawing atlas, 24S913) and the same
file run locally spent about 78 s of the coarse structure step in the null-page
probe (`null_page_react.locate_null_page_overrides`). Offset calibration had
already anchored all 28 leaves in about 6 s.

Six TOC nodes had no printed page. Five were group headings (给水, 热水, 排水,
雨水, 水处理) whose own title never appears as a page heading. For four of
them the search scope was two pages: the previous located page and the first
child's page, with no page in between. The answer was forced (the first child's
page), yet each one ran 3–4 planner rounds and 2 page checks before giving up;
the final range resolver then inferred the first child's page anyway
(`hierarchy_locator._infer_start_from_descendant_overrides`).

## 2. Agreed design

- The null-page walk stays top-down (preorder). Calibration is unchanged.
- **Rule A** — a null-page parent skips the probe and takes its first child's
  page when all of these hold:
  1. Its first child in the pruned working tree is its first child in the TOC
     tree (a pruned first child means the real first child is unknown).
  2. That first child has a page: its own non-rehome override, or, when the
     child is itself a null-page parent, the page the same rule gives it. This
     is a pure computation, so it works top-down; it only ever looks at one
     parent/first-child pair at a time.
  3. No body page can hold the parent's own start: no body page `p` with
     `left <= p < first_child_page`. When `left` is a located page (the
     previous node's start), `left` itself is not a candidate: sharing that
     page is accepted noise of 1–2 pages.
  4. `left <= first_child_page`. Otherwise the existing bad-window path runs.
- **Rule B** (same offset on both sides ⇒ infer) is not done: it can merge a
  multi-page unlisted parent intro into the previous section.
- **Concurrency** — probes whose bounds cannot depend on a still-running probe
  run concurrently. A probe's left bound is the running cursor; an earlier
  probe can only move it up to that probe's right bound. So before a null-page
  node is decided, if any running probe's right bound exceeds the cursor known
  from finished work, wait for running probes first. Otherwise decide and,
  when a probe is needed, start it in the pool. Results are identical to the
  sequential walk.

## 3. Changes

| File | Change |
| --- | --- |
| `document_agent/manifest.py` | Receive `fork_ctx_for_pending` (renamed `fork_tool_context`) and the existing concurrency `10` (renamed `TITLE_LOCATE_CONCURRENCY`) from `toc_anchoring.py`, so `null_page_react` can use both without an import cycle. No new number. |
| `structure/toc_anchoring.py` | Import both from `manifest`; drop the local copies. |
| `structure/null_page_react.py` | Rule A; `toc_nodes` parameter; scheduler over a gevent pool; report rows get `result="inferred_first_child"`; docstrings. |
| `structure/anchoring_primitives.py` | `apply_null_page_locates_and_prune` passes its `toc_nodes` through. |
| Tests | Update the ordering/scope contracts that change; add rule A, pruned-first-child, chain, concurrency and error-propagation tests. |

The inferred match uses the existing source `inferred_descendant` (no code
branches on match source except the rehome flag). It is written to the
overrides like a probe hit, so it narrows later left bounds the same way.

## 4. Upstream and downstream

- Callers: `anchor_hierarchy_from_regimes` (primary and pending TOCs) and
  `anchor_hierarchy_from_offset` (offset, PDF outline, slide routes) both reach
  the walk only through `apply_null_page_locates_and_prune`.
- `bulk_count` is frozen before the walk: inferred matches stay out, like
  probe hits.
- After the walk: `prune_unanchored_toc_leaves`, `_filter_overrides_to_tree`,
  `insert_unconfirmed_sections`, then `resolve_hierarchy_page_ranges`. A parent
  override equal to its first child's page yields no `parent_self_only` span,
  which is the same range the resolver's fallback produced before.
- `skeleton_extractor` buckets the report by `kind`; an inferred row has a
  page, so it counts as located. Row order is unchanged (walk order).
- Shared state: each probe gets a forked context, so `page_text_search_view`
  (set by grep and by strip actions) is never shared. Page rendering for page
  checks stays bounded by the PyMuPDF subprocess pool.
- Nesting: pending TOC calibrations already run in a pool of the same size and
  each runs this walk, so the worst case is the product. Rendering is still
  bounded per process by the subprocess pool, which every page check passes
  through.

## 5. Verification

- Worker unit and contract tests; `make check`.
- Rerun the 55-page atlas to coarse locally: expect 给水/热水/雨水/水处理
  inferred without probes, the same section ranges as before, and 排水 plus
  相关技术资料页 probed concurrently.
