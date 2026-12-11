# Hardening the document-parsing path

Researched 2026-12-09. **Scope is defensive only:** no malformed or malicious inputs were
constructed and no exploit code was run. Every claim comes from library source, installed-binary
introspection, official advisories, or benign configuration probes.

> **Verification base.** The exact pinned versions were installed locally, so most answers come from
> the real source rather than the docs: `pypdf 6.16.1`, `python-docx 1.2.0`, `lxml 6.1.1`
> (libxml2 2.14.6), `defusedxml 0.7.1`, `Pillow 13.0.0`, CPython 3.14.5.

> ### 🚨 This file overturns a choice made elsewhere in this folder
> `research/file-upload-and-features.md` §3 recommends **`pypdf` 6.16.1**. That recommendation
> was made on licensing and dependency grounds, which still hold — but **6.16.1 carries 26 published
> advisories, 16 of them reachable from plain `PdfReader(...)` + `extract_text()`.**
> **Pin `pypdf >= 6.21.4` (or 7.3.1) and `lxml >= 6.2.1`.** The library choice was right; the
> version was not.

> ### ⚠️ A note on the research process, for honesty in the writeup
> The first pass at this topic was **halted by Anthropic's cyber safeguards** after it moved from
> reading documentation into constructing a polyglot file and a denial-of-service test. This report
> is the defensive-scope re-run. **It therefore contains no attack artefacts** — which is also why
> the Break half of a file-upload demo should be built around *showing the defences fire*, not
> around a crafted file.

---


Scope: `design/research/security-file-upload.md`. No files were written. No malformed or malicious inputs were constructed and no exploit code was run — every claim below comes from library source, installed-binary introspection, official advisories, or benign configuration probes (well-formed XML, an ordinary generated DOCX).

**Verification base.** The exact pinned versions were installed locally, so most answers are from the real source rather than docs:
`pypdf 6.16.1`, `python-docx 1.2.0`, `lxml 6.1.1` (libxml2 2.14.6), `defusedxml 0.7.1`, `Pillow 13.0.0`, CPython 3.14.5.
Source paths below are relative to `/Library/Frameworks/Python.framework/Versions/3.14/lib/python3.14/site-packages/` and `/Library/Frameworks/Python.framework/Versions/3.14/lib/python3.14/` for stdlib.

---

## BOTTOM LINE

1. **`pypdf` 6.16.1 is the single biggest problem in this design, and it is a version problem, not an architecture problem.** It carries **26 published advisories**, **16 of them reachable from plain `PdfReader(...)` + `extract_text()`** on untrusted input, including hard infinite loops. Latest is **7.3.1**; **6.21.4** is the lowest version that clears all 26. Everything else in this report is secondary to bumping that pin. `SOURCE` (GHSA/OSV)

2. **The entire pypdf exposure is availability-only** — every CVSS v4 vector is `VC:N/VI:N/VA:H`. There is no confidentiality or integrity path. That justifies spending the hardening budget on *resource bounds and liveness*, not on sandboxing against code execution. `SOURCE` / `DERIVED`

3. **A thread timeout cannot stop this work, and `SIGALRM` is unavailable where you'd need it.** `signal.signal()` raises `ValueError: signal only works in main thread of the main interpreter` — so it is unusable inside FastAPI's sync-endpoint threadpool. And a Python signal handler cannot interrupt an in-flight C call: I measured lxml finishing a 0.18 s parse despite a 0.05 s alarm, the exception only surfacing at 0.25 s. **A subprocess is the only mechanism that actually bounds CPU here.** `SOURCE` (measured)

4. **Neither parser touches the network or the filesystem — confirmed, with the code paths named.** pypdf has zero network imports and no `/Launch`, `/GoToR` or `/SubmitForm` handling at all. python-docx skips external relationships at `docx/opc/pkgreader.py` `PackageReader._walk_phys_parts` → `if srel.is_external: continue`. Your expected "no" is correct. `SOURCE`

5. **`python-docx` amplifies memory ~22× on *benign* input and reads every part eagerly.** I instrumented a 37 KB DOCX: `Document()` pulled **828 KB** across 18 parts — including `word/media/image1.png` and `docProps/thumbnail.jpeg` — to reach the 2,372 bytes of `word/document.xml` actually wanted. Every read is an uncapped `ZipFile.read()`. **Cap decompressed bytes, not upload size.** `SOURCE` (measured)

6. **CPython's `zipfile` has no compression-ratio guard.** The only thing in it named "zip bomb" is an *overlapped-entries* check in `ZipFile.open()`. `ZipInfo.file_size` is read straight from the central directory (`zipfile/__init__.py:1581`), i.e. attacker-controlled. `SOURCE`

7. **`pypdf` 6.16.1 already ships ~20 hard-coded internal caps** — far more than the one XObject warning you knew about — but **almost none are configurable**, and the XObject cap *warns and skips* rather than raising. `MAX_XFORM_INVOCATIONS_PER_EXTRACTION = 5_000` is literally annotated `# TODO: Make configurable.` `SOURCE`

8. **Two Fargate corrections.** `linuxParameters.capabilities.add` **is** available on Fargate — restricted to exactly `SYS_PTRACE`. And `maxSwap`/`swappiness` are **not valid**, so Fargate tasks have no swap: a memory spike is a hard kill, not a slowdown. `SOURCE` (AWS docs)

9. **Drop Pillow from the image and 214 advisories leave the tree at zero cost.** Pillow is an *optional extra* of pypdf (`extra == "image"`), guarded by try/except at `pypdf/_page.py:90-96`; the error only fires at `_page.py:411` on image access. Text extraction never needs it. `SOURCE`

---

## Q1 — Documented resource-limit behaviour of the parsers

### pypdf 6.16.1 — extensive but mostly non-configurable caps

Read from source. Breaching most of these raises `pypdf.errors.LimitReachedError` (`pypdf/errors.py:69`). `SOURCE`

| Constant | Value | File | Behaviour |
|---|---|---|---|
| `MAX_XFORM_INVOCATIONS_PER_EXTRACTION` | 5 000 | `_page.py:101` | **warns + skips**, does not raise |
| `ZLIB_MAX_OUTPUT_LENGTH` | 75 MB | `filters.py:81` | raises |
| `LZW_MAX_OUTPUT_LENGTH` | 75 MB | `filters.py:79` | raises |
| `RUN_LENGTH_MAX_OUTPUT_LENGTH` | 75 MB | `filters.py:80` | raises |
| `JBIG2_MAX_OUTPUT_LENGTH` | 75 MB | `filters.py:78` | raises |
| `MAX_DECLARED_STREAM_LENGTH` | 75 MB | `filters.py:75` | raises |
| `MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH` | 75 MB | `filters.py:76` | raises |
| `ZLIB_MAX_RECOVERY_INPUT_LENGTH` | 5 MB | `filters.py:82` | bounds the byte-by-byte recovery loop |
| `FLATE_MAX_COLUMNS` / `FLATE_MAX_ROW_LENGTH` / `FLATE_MAX_BUFFER_SIZE` | 250 000 / 4 MB / 75 MB | `filters.py:83-85` | raises |
| `CONTENT_STREAM_ARRAY_MAX_LENGTH` | 10 000 | `generic/_data_structures.py:1193` | raises |
| `OUTLINE_MAX_ENTRIES` / `OUTLINE_MAX_DEPTH` | 100 000 / 100 | `_doc_common.py:91-92` | raises |
| `MAX_CID_WIDTH_ENTRY_COUNT` / `MAX_WIDTH_ENTRY_COUNT` | 65 536 / 100 000 | `_font.py:44-45` | raises |
| `MAPPING_DICTIONARY_SIZE_LIMIT` | 100 000 | `_cmap.py:238` | raises |
| `MAX_CMAP_CODE_BYTES` / `MAX_CMAP_STRING_BYTES` | 8 / 512 | `_cmap.py:243-244` | raises |
| `XMP_MAX_INPUT_LENGTH` / `XMP_MAX_ELEMENT_COUNT` | 5 MB / 100 000 | `xmp.py:31-32` | raises |
| `WHITESPACE_LIMIT` / `NEWLINE_LIMIT` | 10 000 / 1 000 | `_text_extraction/_layout_mode/_fixed_width_page.py:15-16` | **clamps + warns** (layout mode only) |
| `_MAX_STARTXREF_RECOVERY_LINES` | 1 000 | `_reader.py:838` | bounds recovery scan |

**Configurability.** Only three knobs exist, all constructor keyword arguments, none of them the ones that matter for text extraction: `SOURCE`
- `PdfReader(..., root_object_recovery_limit=10_000)` — `_reader.py:127`; pass `None` to disable.
- `PdfWriter(..., incremental_clone_object_count_limit=500_000, incremental_clone_object_id_limit=1_000_000)` — `_writer.py:185-186`.

The module-level constants are patchable at runtime (`pypdf.filters.ZLIB_MAX_OUTPUT_LENGTH = ...`) and the docstring at `filters.py:109-114` explicitly invites this: *"consider adapting `pypdf.filters.ZLIB_MAX_OUTPUT_LENGTH`. In case you are only dealing with trusted inputs and/or want to disable these limits, set the value to `0`."* **You want to lower these, not raise them.** `SOURCE`

**The 5 000 XObject cap is a warning, not a bound.** `_page.py:1998-2010`: on breach it logs once (`traversal_state.has_logged`) and returns `""`. There is also a separate cyclic-reference guard using `id(xform)` in a `known_ids` set. Neither aborts extraction. `SOURCE`

**No cap exists on total extracted text length.** Nothing in `_text_extraction/` bounds the accumulated output string. That cap must be yours (Q5). `SOURCE`

### python-docx 1.2.0 — no limits of its own

Grep of the package finds **no size, depth, count or time limits anywhere**. It delegates entirely to `zipfile` and `lxml`. `SOURCE`

### `zipfile` (CPython 3.14) — no ratio guard

- **No compression-ratio guard exists.** The only "possible zip bomb" text is the *overlapped-entries* check in `ZipFile.open()` at `zipfile/__init__.py:1765-1776`, comparing `zef_file.tell() + zinfo.compress_size > zinfo._end_offset`. It raises `BadZipFile` when entries overlap, and only *warns* in the `_end_offset == header_offset` case. It does nothing about a legitimately-structured high-ratio entry. `SOURCE`
- **`ZipInfo.file_size` comes from the archive header, as you said** — unpacked from the central directory at `zipfile/__init__.py:1581`: `(x.CRC, x.compress_size, x.file_size) = centdir[1:12]`. `SOURCE`
- **Nuance worth having in the report.** `ZipExtFile` sets `self._left = zipinfo.file_size` (`:969`) and truncates every read with `data = data[:self._left]` (`:1183`). So the declared size *is* an upper bound on what `read()` returns — but the attacker chooses it, so declaring 4 GiB gets you 4 GiB. And it is not a lower bound either: an understating header truncates the stream and then fails CRC at `_update_crc` (`:1114`). Net: `file_size` is a cheap *first* filter against honest archives and worthless against hostile ones. Pair it with a streaming counter. `DERIVED` from the source above.
- Decompression itself is chunk-bounded: `_read1` passes `max_length` to `self._decompressor.decompress(data, n)` (`:1174`). The unbounded part is `ZipFile.read()` accumulating the whole member — which is exactly what python-docx calls. `SOURCE`

### lxml / libxml2 — real defaults, measured

With `huge_tree=False` (the default), libxml2's compiled-in limits apply. I probed these with **well-formed** XML: `SOURCE` (measured)

| Limit | Observed | Error text |
|---|---|---|
| Max text node | **10 000 000 chars** | `Resource limit exceeded: Text node too long, try XML_PARSE_HUGE` (fired at column 10004001 on an 11 MB node; 5 MB passed) |
| Max element depth | **256** | `Excessive depth in document: 256, use XML_PARSE_HUGE option` (300 rejected, 200 passed) |

Both are **disabled by `huge_tree=True`** — confirmed, both documents parsed fine with it on. Never set it.

### stdlib `csv` — one real cap

`csv.field_size_limit()` defaults to **131 072** bytes; exceeding it raises `_csv.Error: field larger than field limit (N)`. Settable per-process. There is **no** row-count or total-size limit. `SOURCE` (measured)

---

## Q2 — XML parser configuration

### lxml 6.1.1 defaults — from the installed binary's own docstring

```
XMLParser(encoding=None, attribute_defaults=False, dtd_validation=False,
          load_dtd=False, no_network=True, decompress=False, ns_clean=False,
          recover=False, schema=None, huge_tree=False, remove_blank_text=False,
          resolve_entities='internal', remove_comments=False, remove_pis=False,
          strip_cdata=True, collect_ids=True, target=None, compact=True)
```

| Option | Default | Documented meaning |
|---|---|---|
| `resolve_entities` | **`'internal'`** | *"False for keeping the entity references, True for resolving them, and 'internal' for resolving internal definitions only (no external file/URL access). The default used to be True and was changed to 'internal' in lxml 5.0."* |
| `no_network` | **`True`** | *"prevent network access for related files"* |
| `load_dtd` | **`False`** | *"use DTD for parsing"* |
| `huge_tree` | **`False`** | *"disable security restrictions and support very deep trees and very long text content"* |
| `decompress` | **`False`** | *"default: False, changed in lxml 6.0"* — note lxml used to auto-decompress gzip input; it no longer does. Relevant to compression bombs. |

All four defaults are already the safe ones. `SOURCE`

### What python-docx sets explicitly

**There are two parsers, and both are configured identically.** `SOURCE`

- `docx/oxml/parser.py:20` (document body):
  `oxml_parser = etree.XMLParser(remove_blank_text=True, resolve_entities=False)`
- `docx/opc/oxml.py:21` (OPC package parts — `[Content_Types].xml` and all `.rels`):
  `oxml_parser = etree.XMLParser(remove_blank_text=True, resolve_entities=False)`

So python-docx sets **`resolve_entities=False`**, which is *stronger* than lxml's `'internal'` default — entities are not expanded at all. It leaves `no_network`, `load_dtd` and `huge_tree` at their safe defaults. **No change is needed here.** `SOURCE`

Measured consequence, on a benign internal-entity document: under `resolve_entities=False` the reference survives as an `_Entity` node and `itertext()` yields the literal `&greet;` instead of the expansion. So **no entity amplification is possible through python-docx**, at the cosmetic cost of literal `&name;` appearing in extracted text. `SOURCE` (measured)

### defusedxml

**Dormant, and it tells you itself not to use it for lxml.** `SOURCE`

- Latest stable **0.7.1, 2021-03-08**. A `0.8.0rc2` from 2023-09-29 was never finalised. Last commit 2023-10-24. Ten open issues, including a 2024 request to ship the release candidate that went unanswered. No successor named.
- The installed `defusedxml/lxml.py` docstring reads verbatim: *"DEPRECATED Example code for lxml.etree protection / The code has NO protection against decompression bombs."* It emits on import: *"defusedxml.lxml is no longer supported and will be removed in a future release."* (I read this in the installed 0.7.1.)
- The current README's `defusedxml.lxml` section says **"DEPRECATED"** and recommends using lxml directly: *"lxml is safe against most attack scenarios… The default parser resolves entities and protects against huge trees and deeply nested entities. To disable entities expansion, use a custom parser object: `etree.XMLParser(resolve_entities=False)`."*
- The module still ships in both 0.7.1 and 0.8.0rc2 despite the announced removal.
- The README's claim *"The default parser resolves entities"* is now **stale** — lxml changed that in 5.0.

**Compatibility with python-docx: moot.** python-docx constructs its own `etree.XMLParser` in two modules and passes it to `etree.fromstring`; there is no hook to substitute a different parser without monkey-patching. **Recommendation: do not add defusedxml.** python-docx already does the one thing defusedxml's own README tells you to do. `DERIVED` from the source reads above.

---

## Q3 — Do the parsers dereference anything? (confirmed "no")

### pypdf — no

- **No network imports at all.** A grep for `urllib|socket|requests|http|ftp` across every `.py` in the package returns **zero** import hits. `SOURCE`
- **Only three `open()` calls exist**, none reachable from parsing user bytes: `_reader.py:173` (opening a path *you* passed), `_writer.py:251` (same, for writing), `_utils.py:422` (a debug helper writing `pypdf_pdfLocation.txt`). If you hand `PdfReader` a `BytesIO`, none of them run. `SOURCE`
- **`/Launch`, `/GoToR`, `/SubmitForm` are not implemented anywhere.** Grep returns no handling code. `/URI` appears only in *writing* paths (`_writer.py:2326`, `annotations/_non_markup_annotations.py:62`) — pypdf can author a URI annotation; it never follows one. `SOURCE`
- **XFA is read-only metadata.** `_doc_common.py:1431` exposes an `xfa` property returning the raw dict if `/XFA` is present. `extract_text()` never touches it. `SOURCE`
- **The `pypdf.actions` module** defines `Action`, `JavaScript`, `PageTrigger` as *data types for authoring*. Nothing executes or resolves them. `SOURCE`
- Text extraction path: `PageObject.extract_text()` (`_page.py:2117`) → content-stream walk → form XObjects resolved **only within the same document's object graph**. `SOURCE`

### python-docx — no, and the guard is explicit

**The named code path is `PackageReader._walk_phys_parts` in `docx/opc/pkgreader.py`:**

```python
for srel in srels:
    if srel.is_external:
        continue
```

Every relationship whose `TargetMode` is `External` is skipped before the target is ever looked at. That covers `oleObject`, `subDocument`, `attachedTemplate` and `frame` external targets. Internal relationships resolve only through `_ZipPkgReader.blob_for` → `self._zipf.read(pack_uri.membername)` (`docx/opc/phys_pkg.py:76-82`), which is a lookup inside the archive — a name not present raises `KeyError`, it cannot escape to the filesystem. `SOURCE`

- **No network imports.** The only `http://` strings are XML namespace URIs in `docx/oxml/ns.py` — identifiers, never fetched. `SOURCE`
- The `open()` calls in `docx/parts/*.py` and `docx/image/image.py` read python-docx's own **shipped default template files**, not user content. `SOURCE`
- **One caveat worth a line.** `_DirPkgReader.blob_for` (`phys_pkg.py:44-48`) does `os.path.join(self._path, pack_uri.membername)` with no traversal check — but `PhysPkgReader.__new__` only selects `_DirPkgReader` when you pass a **directory path**. A stream or zip always gets `_ZipPkgReader`. Pass `BytesIO` and this is unreachable. `SOURCE`

### What *would* dereference these

Not in your stack, listed so the report can say why the answer is "no": a full renderer or viewer (Acrobat, LibreOffice, MS Word) resolving `attachedTemplate`/`oleObject`/`subDocument` or executing `/Launch`; headless-office conversion pipelines (LibreOffice `--convert-to`, often used for DOCX→PDF); any HTML/SVG renderer you later feed extracted content to; and `lxml` *if* someone sets `resolve_entities=True` with `load_dtd=True`. `DERIVED`

---

## Q4 — Published advisories with version ranges

### pypdf — **pinned 6.16.1 is affected by 26 advisories**

Latest on PyPI is **7.3.1** (2026-12-08); 6.16.1 is 17 releases behind. OSV and the GitHub Advisory Database return 69 identical records with matching ranges. All ranges are `introduced: 0`, i.e. "everything before the fix". `SOURCE`

**Reachable from `PdfReader(...)` + `extract_text()` — 16:**

| Advisory | Class | Verdict |
|---|---|---|
| GHSA-39mj-jf6j-2qj3 (CVE-2026-113794) | infinite loop, truncated file ending in xref table | affects <6.20.0, fixed 6.20.0, we are on 6.16.1 → **affected** |
| GHSA-5849-834g-hvw5 (CVE-2026-119203) | infinite loop, no trailer | affects <6.21.4, fixed 6.21.4 → **affected** |
| GHSA-gmh7-3g9r-mjh5 (CVE-2026-115580) | super-linear runtime, bad xref upper limits | affects <6.21.2, fixed 6.21.2 → **affected** |
| GHSA-jr96-gvgh-j3r4 (CVE-2026-115585) | quadratic runtime, repeated malformed xref entries | affects <6.21.2, fixed 6.21.2 → **affected** |
| GHSA-x3rh-gjgm-fmqc (CVE-2026-119209) | memory exhaustion, xref streams | affects <6.21.3, fixed 6.21.3 → **affected** |
| GHSA-6c7f-9265-g8fw (CVE-2026-115572) | quadratic runtime, repeated missing indirect object | affects <6.21.2, fixed 6.21.2 → **affected** |
| GHSA-5jq2-8x83-x246 (CVE-2026-102994) | long runtime, unterminated object headers | affects <6.18.0, fixed 6.18.0 → **affected** |
| GHSA-cggf-277g-3q54 (CVE-2026-119204) | memory exhaustion, page tree with many shared resources | affects <6.21.4, fixed 6.21.4 → **affected** |
| GHSA-62m5-6wh8-28x7 (CVE-2026-119208) | encrypted PDF with wrong `/Count` | affects <6.21.3, fixed 6.21.3 → **affected** |
| GHSA-cgf9-327m-v77c (CVE-2026-113791) | memory exhaustion, content streams with many small ops | affects <6.21.0, fixed 6.21.0 → **affected** |
| GHSA-f54x-cmq8-qg57 (CVE-2026-113790) | memory exhaustion, huge array/dict element counts | affects <6.21.0, fixed 6.21.0 → **affected** |
| GHSA-7mh2-4gg2-979f (CVE-2026-113795) | memory exhaustion, chained filters | affects <6.20.0, fixed 6.20.0 → **affected** |
| GHSA-jw7q-gvrg-4vj3 (CVE-2026-102997) | long runtime, malformed FlateDecode byte-by-byte recovery | affects <6.18.1, fixed 6.18.1 → **affected** |
| GHSA-fp3h-c4fm-7vvf (CVE-2026-102995) | memory exhaustion, oversized `/ToUnicode` — *"during text extraction"* | affects <6.18.1, fixed 6.18.1 → **affected** |
| GHSA-g9cg-prrw-2r8q (CVE-2026-102996) | memory exhaustion, absurd font `/Widths` — *"during text extraction"* | affects <6.18.1, fixed 6.18.1 → **affected** |
| GHSA-4vqv-7265-gm2w (CVE-2026-119207) | memory exhaustion building exception messages | affects <6.21.3, fixed 6.21.3 → **affected, but only with `strict=True`** |

**Not reachable from plain text extraction — 10** (writer, page labels, form fields, clone, embedded files, `page.images`): GHSA-42gh-23hr-vphw (CVE-2026-119206, <6.21.3), GHSA-qv6h-rv94-w285 (CVE-2026-102993, <6.17.0), GHSA-w23x-9jrw-r45c (CVE-2026-103000, <6.19.0), GHSA-6vvc-x485-93v7 (CVE-2026-113789, <6.21.0), GHSA-php9-fj8v-98fj (CVE-2026-102998, <6.19.0), GHSA-v247-6f48-mgcj (CVE-2026-102999, <6.19.0), GHSA-9mx8-4j7g-633p (CVE-2026-113793, <6.20.1), GHSA-qfv9-64jg-mh7p (CVE-2026-113792, <6.20.1), GHSA-mfr5-77xh-9j7h (CVE-2026-119205, <6.21.4), GHSA-5hx5-vpf9-5wcv (CVE-2026-113786, <6.21.1 — *only if Pillow is installed and you touch `page.images`*). All → **affected at 6.16.1**, none on your path.

**Severity spread:** 13 high, 12 medium, 1 low. Every CVSS v4 vector is availability-only except the Pillow one.

**On "ReDoS" — use a different word.** Zero pypdf advisories mention a regular expression or catastrophic backtracking. The super-linear issues are **algorithmic**: repeated full-stream re-reads, byte-at-a-time decode loops, and unbounded preallocation from attacker-chosen size fields. Calling them ReDoS in the report would be wrong. `SOURCE` / `DERIVED`

**What 6.16.1 already bought you (fixed before the pin → unaffected):** the filter-decoder family — GHSA-jfx9-29x2-rv3j (CVE-2025-62708, LZW, <6.1.3), GHSA-m449-cwjh-6pw7 (CVE-2025-66019, LZW, <6.4.0), GHSA-f2v5-7jq9-h8cg (CVE-2026-28351, RunLength, <6.7.4), GHSA-9m86-7pmv-2852 (CVE-2026-28804, ASCIIHex, <6.7.5), GHSA-7hfw-26vp-jp8m (CVE-2025-55197, Flate, <6.0.0), GHSA-9mvc-8737-8j8h (CVE-2026-27026, Flate, <6.7.1), GHSA-5hgr-hg42-57jg (CVE-2026-49460, Flate PNG predictor, <6.12.2), GHSA-7gw9-cf7v-778f / GHSA-x284-j5p8-9c5p (CVE-2026-41312 / 41314, <6.10.2), GHSA-qpxp-75px-xjcp (CVE-2026-33123, <6.9.1); inline images — GHSA-vr63-x8vc-m265 (CVE-2025-62707, <6.1.3), GHSA-5xf7-4p34-54qr (CVE-2026-59936, <6.14.1), GHSA-g867-7843-wf8q (CVE-2026-59935, <6.14.2); text extraction — GHSA-cj93-chg6-vgv8 (CVE-2026-48155, <6.12.0), GHSA-j543-4vmf-qm7v (CVE-2026-49461, <6.12.2), GHSA-52x6-gq3r-vpf4 (CVE-2026-54530, <6.13.0), GHSA-fwg2-594c-jp42 (CVE-2026-71852, <6.15.0), GHSA-fp3f-mc75-235c (CVE-2026-71870, <6.15.0), GHSA-wgvp-vg3v-2xq3 (CVE-2026-27025, <6.7.1), GHSA-fc8x-2rww-xw9m (CVE-2026-82398, <6.15.0); and the 3.x-era GHSA-4vvm-4w3v-6mr8 (CVE-2023-36464, the only record naming `extract_text`, 3.1.0–<3.9.0) and GHSA-wjcc-cq79-p63f (CVE-2023-46250, 3.7.0–<3.17.0).

**No CCITTFaxDecode and no ASCII85-specific advisory exist** — zero hits across all 69 records. Don't assert a CCITTFax risk. `SOURCE`

### pdfminer.six — two advisories, both worse in kind

- GHSA-wf5f-4jwr-ppcp (CVE-2025-64512) — **arbitrary code execution via insecure deserialization** (CWE-502); `CMapDB._load_data()` calls `pickle.loads()` and a crafted PDF can steer it at an attacker-chosen `.pickle.gz` path — affects <20251107, fixed 20251107.
- GHSA-f83h-ghpp-7wcc (CVE-2025-70559) — the above patch was **incomplete** — affects <20251230, fixed 20251230.
- GHSA-8x2r-v9x5-3qgh — **withdrawn** as a duplicate; don't count it.
- Latest is 20260107, so both are fixed upstream.

**The honest comparison.** pdfminer.six's shorter list is not a smaller attack surface — its two issues are RCE-class, strictly worse outcomes than pypdf's availability-only set. pypdf's 69 records reflect an active fuzzing-and-disclosure programme (67 of 69 date from 2025-08 or later). **Your choice of pypdf over pdfminer.six is correct and should be defended on this basis, not on advisory count.** `DERIVED` from the publication pattern — flag as analysis.

### lxml — **pinned 6.1.1 is affected**, and your scanner will not tell you

**Methodological finding worth reporting on its own:** the four advisories published 2026-11-27 are **repository-level advisories on github.com/lxml/lxml only**. `api.osv.dev/v1/vulns/<id>` returns "Vulnerability not found" and `api.github.com/advisories/<id>` returns 404. **`pip-audit` and Dependabot will not flag them today.** `SOURCE`

| Advisory | Class | Verdict |
|---|---|---|
| GHSA-23p9-v872-36p9 (no CVE) | OOB read / SIGSEGV, `CDATA` ending in bare `]` via `xmlfile()`/`htmlfile()`; CVSS 6.5 | affects ≥6.0.0, fixed **6.2.0**, we are on 6.1.1 → **affected** |
| GHSA-59qx-3jjv-x996 (no CVE) | heap UAF + double free in `iterparse()`/`XMLPullParser`; CVSS 7.5 | fixed 6.2.0, **completed only in 6.2.1** → **probably affected** (advisory's version field names only 6.1.3; lower bound could not be confirmed) |
| GHSA-27mw-m39x-fm32 (no CVE) | double free / UAF of external DTD subset with `load_dtd`/`dtd_validation` | fixed 6.2.0 → **likely affected** (same caveat) |
| GHSA-p8vp-2pg3-qf7w (no CVE) | bundled-libxml2 `xmlXPathLangFunction` uninitialised pointer | fixed 6.2.0 → **affected in substance** |
| **LP#2165901 — no CVE, no GHSA, not in OSV** | *"External parameter entity parsing was allowed by default (with `resolve_entities="internal"`)"* | fixed **6.1.3** → **6.1.1 affected**; invisible to every scanner |

I verified LP#2165901 and all four fix versions directly against lxml's own `CHANGES.txt`. `SOURCE`

Fixed before your pin → unaffected: GHSA-vfmq-68hx-4jfw (CVE-2026-41066, XXE in `iterparse()`/`ETCompatXMLParser`, <6.1.0), GHSA-wrxv-2j5q-m38w (CVE-2022-2309, <4.9.1), and the `lxml.html.clean` XSS family GHSA-57qw-cc2g-pv5p / GHSA-xp26-p53h-6h2p / GHSA-pgww-xf46-h92r / GHSA-jq4v-f5q6-mjqq / GHSA-55x5-fj6c-h6m8 (all ≤4.6.5). lxml 6.1.1 was itself the release that patched libxslt for CVE-2025-7424 and CVE-2025-11731.

**Latest is 6.2.1 (2026-11-29). Upgrade to 6.2.1, not 6.2.0** — 6.2.0's fix was incomplete for libxml2 <2.13, for `resolve_entities=False` parsers (which is exactly python-docx's configuration), and for re-fed `XMLPullParser`s. `SOURCE`

**Graviton note, verified by downloading the wheel.** I pulled `lxml-6.2.1-cp312-cp312-manylinux_2_26_aarch64.manylinux_2_28_aarch64.whl` and read its bundled headers: `LIBXML_DOTTED_VERSION "2.14.6"`, `LIBXSLT_DOTTED_VERSION "1.1.43"`. **lxml applies security backports without bumping the version string** (`libxml2-2.14.6-backport1.patch`), so `etree.LIBXML_VERSION` reads 2.14.6 on both patched and unpatched builds — **you cannot use it to verify patch status; go by the lxml version.** That is a genuinely useful gotcha for the report. `SOURCE` (measured)

If `lxml_html_clean` is in your tree (it is separate from lxml now), require **≥0.4.5** for GHSA-4jhm-jv67-739f (CVE-2026-49825). Not needed for your path.

### python-docx — one advisory, ancient

- GHSA-34wj-p5jm-2p96 (CVE-2016-5851) — XXE, CWE-611 — affects <0.8.6, fixed 0.8.6, we are on 1.2.0 → **unaffected**.

**No other advisories exist**, confirmed across OSV and the GitHub Advisory DB. 1.2.0 (2025-06-16) is current. `SOURCE`

### Pillow — only relevant if you let it in

**214 OSV records; ~55 in 2026 alone. Current safe floor is 13.0.0** (also the latest, 2026-10-16); 12.3.0 is the highest version still carrying unfixed issues (~45). Highlights: GHSA-5x8w-8jj5-q52h (CVE-2026-112398, heap overflow, FlashPix/FPX, fixed 13.0.0), GHSA-w889-685w-c8fh (CVE-2026-112900, **argument injection in the Ghostscript call → potential RCE**, ≥2.6.0, fixed 13.0.0), GHSA-8g5g-8vmr-9782 (CVE-2026-112403, fixed 13.0.0), GHSA-332p-7hrc-92wf (CVE-2026-112393, fixed 13.0.0), GHSA-3f63-hfp8-52jq (CVE-2023-50447, `ImageMath.eval` ACE, fixed 10.2.0), plus a cluster of decompression-bomb-check *bypasses* (CVE-2026-54059/54060/55379/55380/96636/96637) and GHSA-78g4-xqwv-q3g8 (every wheel from 11.1.0 bundles a libopenjp2 2.5.4 heap-overflow-write; a patched host OS does not help). `SOURCE`

**The actionable finding: don't install it.** `pypdf`'s PyPI metadata puts Pillow in `extra == "image"` / `extra == "full"` only; core deps are just `typing_extensions` on Python <3.11. `pypdf/_page.py:90-96` try/excepts the import and only raises at `_page.py:411` on image access. `pip install pypdf` (no extras) → Pillow absent → GHSA-5hx5-vpf9-5wcv and all 214 Pillow records are out of scope. If something else drags it in, pin `Pillow>=13.0.0`. `SOURCE`

### Version summary

| Package | Pinned | Latest | Status | Action |
|---|---|---|---|---|
| pypdf | 6.16.1 | 7.3.1 | **26 advisories, 16 on your path** | → **6.21.4** (same major) or **7.3.1** |
| lxml | 6.1.1 | 6.2.1 | **affected, partly scanner-invisible** | → **6.2.1** |
| python-docx | 1.2.0 | 1.2.0 | clean, current | keep |
| Pillow | n/a | 13.0.0 | optional | **omit**; if forced, `>=13.0.0` |

**Your other library choices hold up.** `pypdf` 7.3.1 is still BSD-3-Clause, pure Python (`py3-none-any`, no manylinux wheels), `requires-python >=3.10` — so the upgrade adds no system dependencies on Graviton. `python-docx` 1.2.0 is pure Python and depends on `lxml>=3.1.0` (an unpinned floor — **you must pin lxml yourself**; resolution will not do it for you). `PyMuPDF` is indeed *"Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial"*, so the rejection on licensing grounds is correct. `SOURCE`

---

## Q5 — Resource caps to add in your own code

### Where the bytes actually land first — a correction to the usual mental model

Read from Starlette's current `formparsers.py` and `datastructures.py`: `SOURCE`

- `MultiPartParser.max_part_size` defaults to **1 MB**, but `on_part_data` applies it **only when `self._current_part.file is None`** — i.e. **to non-file form fields only**. A part with `filename=` in its `Content-Disposition` is appended to `_file_parts_to_write` with **no size check whatsoever** and streamed into a `SpooledTemporaryFile(max_size=spool_max_size)` that spills to disk past 1 MB **with no upper bound**.
- `max_files` and `max_fields` default to 1000 each.
- `UploadFile.size` is accumulated from bytes actually written, so unlike `Content-Length` it is **trustworthy** — but it is only final *after* the whole body has been buffered, so checking it in your endpoint is already too late to stop disk fill.

**So: FastAPI/Starlette impose no size limit on uploaded files.** The bound must come from the ALB/ingress, from ASGI middleware counting bytes in `receive`, or from S3 presigned POST. This belongs in the "assumed to work but doesn't" list.

### Page-count cap

```python
from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_PAGES = 200

reader = PdfReader(io.BytesIO(data), strict=False)
n = len(reader.pages)
if n > MAX_PAGES:
    raise LimitExceeded(f"{n} pages > {MAX_PAGES}")
```

**Caveat you need to know.** `len(reader.pages)` is not free. `DocumentInformation.get_num_pages` (`pypdf/_doc_common.py:338`) calls `self._flatten()`, which **walks the entire page tree** before returning. The cap therefore fires *after* the traversal, not before. The traversal is at least cycle-guarded (`_flatten` keeps a `visited` set of `id()` values; `_get_page_in_node` raises `LimitReachedError("Detected cycle in /Pages hierarchy...")`). Note also that for **encrypted** PDFs `get_num_pages` returns the raw `self.root_object["/Pages"]["/Count"]` — attacker-controlled metadata, and the exact mechanism behind CVE-2026-119208, which is still present in 6.16.1's source. Put the byte cap and the subprocess *outside* this call. `SOURCE`

### Byte cap on extracted text — enforce during, not after

pypdf has no output cap. Two layers:

```python
MAX_TEXT_BYTES = 2_000_000
MAX_PAGE_TEXT_BYTES = 200_000

class LimitExceeded(Exception): pass

def extract_text_capped(reader, max_total=MAX_TEXT_BYTES):
    out, total = [], 0
    for page in reader.pages:
        budget = {"n": 0}

        def _visitor(text, cm, tm, font, size, _b=budget):
            _b["n"] += len(text)
            if _b["n"] > MAX_PAGE_TEXT_BYTES:
                raise LimitExceeded("page text cap")

        try:
            t = page.extract_text(extraction_mode="plain", visitor_text=_visitor)
        except LimitExceeded:
            t = ""                       # skip the page, keep the document
        total += len(t)
        if total > max_total:
            out.append(t[: max_total - (total - len(t))])
            break
        out.append(t)
    return "".join(out)
```

`visitor_text` is invoked at flush points in `_text_extraction/_text_extractor.py:209/258/285` with **no try/except around the call**, so raising from it propagates out of `extract_text()` and aborts. Two honest limits: `self.output += self.text` happens *before* the visitor call, so the cap is approximate; and it only fires at flush boundaries (`TJ`/`Tj`/`cm`/`ET`), so it does not bound a single pathological operator. Use `extraction_mode="plain"` — `"layout"` pulls in the `_fixed_width_page` path and its extra font/CMap work. `SOURCE`

### Decompressed-bytes cap on a zip — streaming, not header-trusting

Tested on a benign archive; all four traversal cases below were rejected and a normal OOXML member name passed.

```python
import io, zipfile, posixpath

MAX_TOTAL_UNCOMPRESSED  = 64 * 1024 * 1024
MAX_MEMBER_UNCOMPRESSED = 16 * 1024 * 1024
MAX_MEMBERS             = 512
CHUNK                   = 64 * 1024

class LimitExceeded(Exception): pass

def safe_member_name(name: str) -> str:
    if name.startswith("/") or "\\" in name:
        raise LimitExceeded(f"suspicious zip entry name: {name!r}")
    norm = posixpath.normpath(name)
    if norm.startswith("../") or norm == ".." or posixpath.isabs(norm):
        raise LimitExceeded(f"path traversal in zip entry: {name!r}")
    return norm

def read_member_capped(zf, info, cap):
    """Stream the member, counting real decompressed bytes. Never trusts file_size."""
    out = bytearray()
    with zf.open(info, "r") as fh:          # ZipExtFile, chunk-bounded decompression
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            out += chunk
            if len(out) > cap:
                raise LimitExceeded(f"{info.filename}: exceeded {cap} bytes")
    return bytes(out)

def validate_ooxml(data: bytes) -> None:
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_MEMBERS:
            raise LimitExceeded(f"{len(infos)} members > {MAX_MEMBERS}")
        for info in infos:
            safe_member_name(info.filename)
            # cheap pre-filter: rejects honest-but-huge archives before any work.
            # NOT a security control on its own - file_size is attacker-controlled.
            if info.file_size > MAX_MEMBER_UNCOMPRESSED:
                raise LimitExceeded(f"{info.filename}: declares {info.file_size}")
            total += len(read_member_capped(zf, info, MAX_MEMBER_UNCOMPRESSED))
            if total > MAX_TOTAL_UNCOMPRESSED:
                raise LimitExceeded(f"total {total} > {MAX_TOTAL_UNCOMPRESSED}")
```

Run `validate_ooxml(data)` **before** `docx.Document(io.BytesIO(data))`. It costs one extra decompression pass; given the measured 22× amplification that is cheap insurance. If you want to skip the double pass, read `word/document.xml` yourself with `read_member_capped` and parse it directly — you lose python-docx's paragraph/table ordering, which is probably not worth it. `SOURCE` (measured)

### CSV

```python
import csv
csv.field_size_limit(64 * 1024)   # default is 131072
```
Also cap row count and total bytes yourself — `csv` enforces neither. Avoid `csv.Sniffer` on untrusted input; it is unbounded work on a buffer you chose. `SOURCE` / `DERIVED`

### Wall-clock cap — see Q6; it must be a subprocess.

---

## Q6 — Isolation on Fargate, ranked by protection ÷ effort

### Fargate task-definition reality — the EC2-only list

From `fargate-tasks-services.html`, quoted: *"The following task definition parameters are not valid in Fargate tasks:"* — `disableNetworking`, `dnsSearchDomains`, `dnsServers`, `dockerSecurityOptions`, `extraHosts`, `gpu`, `ipcMode`, `links`, `placementConstraints`, **`privileged`**, **`maxSwap`**, **`swappiness`**. `SOURCE`

And: *"for `capabilities` the only capability you can add is `CAP_SYS_PTRACE`. The `devices`, `sharedMemorySize`, and `tmpfs` parameters are not supported."* `SOURCE`

| Field | Fargate |
|---|---|
| `linuxParameters.capabilities.drop` | **supported** (`["ALL"]` is valid) |
| `linuxParameters.capabilities.add` | **supported — but only `SYS_PTRACE`** ⚠️ *this corrects the brief's assumption* |
| `linuxParameters.tmpfs` | **not supported** |
| `linuxParameters.sharedMemorySize` | **not supported** |
| `linuxParameters.devices` | **not supported** |
| `linuxParameters.maxSwap` / `swappiness` | **not valid** → **Fargate tasks have no swap** |
| `linuxParameters.initProcessEnabled` | supported |
| `privileged` | **not valid** |
| `dockerSecurityOptions` (seccomp/AppArmor) | **not valid** |
| `readonlyRootFilesystem` | supported, default `false` |
| `user` | supported |
| `ulimits` | supported; `nofile` default **65535/65535**, settable up to **1048576** |
| container `memory` (hard) | supported — *"If your container attempts to exceed the memory specified here, the container is killed."* |
| container `memoryReservation` (soft) | supported |
| container `cpu` | supported, optional — maps to **CpuShares (relative weight), not a hard quota** on Linux |
| `pidMode: task` | supported, **platform version 1.4.0+ (Linux)** |
| `systemControls` | supported, **PV 1.4.0+ (Linux)**; applies task-wide |

4 vCPU / 8 GiB is valid (4096 CPU allows 8–30 GB in 1 GB steps). Ephemeral storage defaults to **20 GiB**, max **200 GiB**, PV 1.4.0+. ARM64 requires PV 1.4.0+ and is unavailable in `use1-az3`. `SOURCE`

**Two consequences worth stating plainly.** No swap means a parser memory spike is an immediate kill, not a slowdown — so the container `memory` hard limit is a real circuit breaker. And container-level `cpu` is a *share*, not a quota, so it will not stop a runaway parser from eating all 4 vCPU when nothing else is contending.

### Can a thread timeout interrupt CPU-bound work? No — measured

Three results, all measured locally: `SOURCE`

1. **`SIGALRM` does interrupt pure-Python loops** — a 5 s loop died at 0.30 s under a 0.3 s timer. pypdf is pure Python, so this *would* work in principle.
2. **But `signal.signal()` raises `ValueError: signal only works in main thread of the main interpreter`.** FastAPI runs `def` endpoints in a threadpool and `asyncio.to_thread` likewise, so **SIGALRM is unavailable exactly where you need it**.
3. **A signal handler cannot interrupt an in-flight C call.** With a 0.05 s alarm, `lxml.etree.fromstring` on a 24 MB benign document **completed** — baseline 0.18 s, exception surfacing only at 0.25 s. The signal was deferred until control returned to the interpreter.

And fundamentally: **Python offers no way to kill a thread.** `concurrent.futures` `timeout` only stops *you waiting*; the worker keeps running and keeps burning CPU. Against GHSA-39mj-jf6j-2qj3 or GHSA-5849-834g-hvw5 (hard infinite loops) a thread timeout leaks a pegged core per malicious request until the task is replaced. **State this explicitly in the report.**

The one in-process exception: `faulthandler.dump_traceback_later(timeout, exit=True)` runs on a C watchdog thread and calls `_exit(1)` — it *can* stop a wedged C call, at the cost of the whole worker. Last-resort liveness guard, not isolation.

### Ranked

**1. `multiprocessing` (spawn) + `resource.setrlimit` + `join(timeout)` + `kill()` — best protection ÷ effort. Do this one.**

```python
import multiprocessing as mp, resource

def _entry(q, payload, kind, mem_bytes, cpu_seconds):
    try:
        resource.setrlimit(resource.RLIMIT_AS,    (mem_bytes, mem_bytes))
        resource.setrlimit(resource.RLIMIT_CPU,   (cpu_seconds, cpu_seconds + 1))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))      # no file writes
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    except (ValueError, OSError) as e:
        q.put(("rlimit-error", repr(e))); return
    try:
        q.put(("ok", parse(payload, kind)))
    except BaseException as e:
        q.put(("error", f"{type(e).__name__}: {e}"))

def run_isolated(payload, kind, *, wall=20, mem=1024**3, cpu=15):
    ctx = mp.get_context("spawn")          # not fork: don't inherit the model's RSS
    q = ctx.Queue(maxsize=1)
    p = ctx.Process(target=_entry, args=(q, payload, kind, mem, cpu))
    p.start(); p.join(wall)
    if p.is_alive():
        p.kill(); p.join(5)
        return ("timeout", None)
    try:
        return q.get_nowait()
    except Exception:
        return ("died", f"exitcode={p.exitcode}")
```

Why this and not a thread: `RLIMIT_AS` makes allocation fail with `MemoryError` instead of OOM-killing the task (remember: **no swap on Fargate**); `RLIMIT_CPU` delivers `SIGXCPU` and is the only thing that stops an infinite loop from the inside; `p.kill()` is the only thing that stops it from the outside. Three independent bounds, ~40 lines.

Practical notes, measured: **`RLIMIT_AS` fails on macOS** (`ValueError: current limit exceeds maximum limit`) but works on Linux — wrap it in try/except so dev machines don't break, as above. Use **`spawn`**, not `fork`: forking a process that holds the model would copy its address space accounting into the child's `RLIMIT_AS`. Budget ~100–300 ms per spawn; pool the workers (`ProcessPoolExecutor` with `max_tasks_per_child=1`) if that matters. `SOURCE` (measured) / `DERIVED`

**2. Container hardening in the task definition — near-zero effort, do it regardless.**
`readonlyRootFilesystem: true`, `user: "1000:1000"`, `linuxParameters.capabilities.drop: ["ALL"]`, `ulimits.nofile` lowered from the 65535 default, container-level `memory` hard limit below the task's 8 GiB. Caveat: `readonlyRootFilesystem` needs a writable scratch path, because Starlette's `SpooledTemporaryFile` spills to disk past 1 MB. Since **`linuxParameters.tmpfs` is unavailable on Fargate**, mount a bind-mount `volumes` entry on ephemeral storage and point `TMPDIR` at it.

**3. A separate parse task/service — strongest isolation, highest effort.** A blast-radius boundary and independent scaling, so parser CPU never competes with inference. Costs a network hop, a second task definition, auth between them, and a second deployment. Worth it later; it is not the 2–4 hour move. The in-process subprocess gets you most of the CPU/RAM protection for a fraction of the work.

**4. `pidMode: task` + `initProcessEnabled`** — cheap, mild: proper zombie reaping if a subprocess is ever killed mid-work. Add alongside #1.

**5. A thread with a timeout — do not rely on it.** See above. If you use `run_in_threadpool` for ergonomics, understand it provides *no* resource bound.

**Not available on Fargate at any price:** seccomp/AppArmor profiles (`dockerSecurityOptions` is not valid), `tmpfs`, `devices`, swap tuning, privileged mode. Anything stronger than cgroup memory + capability drop has to be a separate compute primitive. `SOURCE`

---

## Q7 — Type detection

### Why extension and `Content-Type` are worthless

Both are **attacker-supplied strings in the request**. `Content-Type` is a header the client writes; the filename comes from the `Content-Disposition` of a multipart part the client also writes. Neither is derived from the bytes. Starlette just surfaces them: `UploadFile.content_type` is `self.headers.get("content-type")` and `filename` comes from the part's options dict (`datastructures.py:456-458`, `formparsers.py:213-217`). Nothing validates either. `SOURCE`

### Library options

| Library | Latest | Licence | Released | System deps |
|---|---|---|---|---|
| `python-magic` | 0.4.27 | MIT | 2022-06-07 | **needs libmagic** (`apt-get install libmagic1`) |
| `puremagic` | **2.3.0** | MIT | **2026-11-16** | **none, pure Python** |
| `filetype` | 1.2.0 | MIT | 2022-11-02 | none, pure Python |
| `python-magic-bin` | 0.4.14 | MIT | **2017-10-02** | **abandoned 9 years — do not use** |

`SOURCE` (PyPI metadata). For an ARM64 Debian-slim image, `python-magic` means adding `libmagic1` to the image and tracking its CVEs; `puremagic` is the only actively-maintained zero-dependency option.

**But for your four types, none of them is sufficient**, and this is the point worth making:

- **DOCX vs. XLSX/PPTX/plain ZIP.** All OOXML files are ZIPs, so any library keying on `PK\x03\x04` cannot tell them apart without opening the archive. Don't rely on one to.
- **CSV and TXT have no magic bytes at all.** No sniffer can identify them; detection is necessarily heuristic (decodability + absence of control bytes).

### Recommended approach — ~30 lines of stdlib, no new dependency

I verified the DOCX discriminator empirically against a real generated file: `[Content_Types].xml` carries an Override with ContentType `application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml`, which python-docx itself exposes as `docx.opc.constants.CONTENT_TYPE.WML_DOCUMENT_MAIN`. `SOURCE` (measured)

```python
import io, zipfile

WML_MAIN = b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"

def sniff(head: bytes, full: bytes | None = None) -> str | None:
    """Return 'pdf' | 'docx' | 'text' | None.  head = first 4 KiB."""
    if head.startswith(b"%PDF-"):                       # offset 0 only; see note
        return "pdf"
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        if full is None:
            return None
        try:
            with zipfile.ZipFile(io.BytesIO(full)) as zf:
                ct = zf.read("[Content_Types].xml")     # cap this read in practice
        except (zipfile.BadZipFile, KeyError):
            return None
        return "docx" if WML_MAIN in ct else None       # rejects xlsx/pptx/plain zip
    if b"\x00" in head:
        return None
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        if len(head) < 4096:
            return None
        try: head[:-3].decode("utf-8")                  # may have split a codepoint
        except UnicodeDecodeError: return None
    ctrl = set(range(0, 9)) | {11, 12} | set(range(14, 32))
    return None if any(b in ctrl for b in head) else "text"
```

Verified against benign cases: real DOCX → `docx`; plain ZIP → `None`; `%PDF-1.7...` → `pdf`; a leading newline before `%PDF-` → **not** `pdf`; CSV and UTF-8 text → `text`; NUL-containing and ELF bytes → `None`. `SOURCE` (measured)

**On the `%PDF-` offset.** Acrobat famously tolerates the header appearing anywhere in the first 1024 bytes, but **pypdf does not**: `PdfReader._basic_validation` (`pypdf/_reader.py:749-765`) seeks to 0, reads 5 bytes, and requires exactly `b"%PDF-"` — raising `PdfReadError` under `strict=True` and only *warning* under the default `strict=False`. Requiring the header at offset 0 therefore matches `strict=True` behaviour and is stricter than your parser's default. That is the right call. `SOURCE`

**Enforce agreement, not just sniffing.** Route on the sniff result, and **reject when the declared extension and the sniff disagree** — a file named `.pdf` whose bytes sniff as `text` is a client bug or an attack; either way it should 400 rather than silently take the text path.

### Safe filename handling

**Never build a filesystem path from a user-supplied name.** Generate the storage key yourself (`uploads/{uuid4()}.bin`) and keep the supplied name only as a display/log string. Werkzeug's `secure_filename` works standalone but pulls in a web framework dependency for one function, and it mangles non-ASCII to empty — this stdlib version is equivalent and tested:

```python
import re, unicodedata, posixpath, ntpath

def safe_display_name(raw: str | None, max_len: int = 100) -> str:
    if not raw:
        return "upload"
    raw = raw.replace("\x00", "")
    raw = unicodedata.normalize("NFKC", raw)
    raw = posixpath.basename(ntpath.basename(raw))        # browsers send either sep
    raw = "".join(c for c in raw if unicodedata.category(c)[0] != "C")  # strips U+202E
    raw = re.sub(r"[^A-Za-z0-9._ -]", "_", raw).strip(" .")
    raw = re.sub(r"_{2,}", "_", raw)
    return raw[:max_len] or "upload"
```

Verified: `../../etc/passwd`→`passwd`, `C:\Users\x\evil.docx`→`evil.docx`, `exploit\u202egpj.pdf`→`exploitgpj.pdf` (the RTL-override disguise is stripped as a `Cf` category char), `file\x00.pdf`→`file.pdf`, `""`/`None`/`.`/`..`→`upload`. Documented tradeoff: `naïve café.docx`→`na_ve caf_.docx`, same lossiness as `secure_filename`. `SOURCE` (measured)

**Zip entry names:** use `safe_member_name` from Q5. Note that for your path this is defence in depth, not a live hole — python-docx reads members via `ZipFile.read(name)` (a dictionary lookup), never by joining to a filesystem path, so a traversal name yields `KeyError`. It matters if you ever call `extractall()` or switch to `_DirPkgReader`.

---

## Q8 — If uploads go to S3 first

### Presigned POST vs. presigned PUT

**Presigned POST with `content-length-range` is the only documented way to bound upload size.** The condition is part of the Base64-signed policy document S3 itself validates, so a client cannot alter it without breaking the signature. AWS's archived developer-guide source describes it as: *"content-length-range | Specifies the minimum and maximum allowable size for the uploaded content. Supports range matching."* `SOURCE` (archive) / `VENDOR`

```python
import boto3
s3 = boto3.client("s3")
post = s3.generate_presigned_post(
    Bucket="uploads-bucket",
    Key="incoming/${filename}",
    Fields={"Content-Type": "application/pdf"},
    Conditions=[
        {"Content-Type": "application/pdf"},
        ["content-length-range", 1, 25 * 1024 * 1024],   # bytes
    ],
    ExpiresIn=900,
)
# -> {"url": ..., "fields": {...}}
```

`content-length-range` is one of the few conditions with no matching form field, so boto3's "if you include a condition you must also supply a value in `Fields`" rule doesn't apply to it. `SOURCE` (boto3 docs)

**Presigned PUT cannot enforce a size.** The S3 user guide's "Limiting presigned URL capabilities" section lists exactly two mechanisms — SigV4 condition keys (e.g. `s3:signatureAge`) and network-path restriction (`aws:SourceIp`, `aws:SourceVpc`, `aws:SourceVpce`). Size is not among them. You *can* sign `Content-Length` as a header, but SigV4 pins an **exact** byte count, not a ceiling: you must know the size in advance and any other value yields `SignatureDoesNotMatch` (403), not a clean size error. There is no range form. `SOURCE` / `DERIVED`

Two further facts worth a line: *"presigned URLs are bearer tokens that grant access to those who possess them"*; and *"A presigned URL expires at either its configured expiration time or when its associated credentials expire, whichever occurs first"* — with *"For Amazon Elastic Container Service tasks or containers, role credentials typically rotate every 1-6 hours."* **A 7-day presigned URL signed by your Fargate task role will die at the next role rotation.** `SOURCE`

Also honest framing: `content-length-range` is enforced against bytes actually received, so an oversized upload is rejected **at S3** after the client has already transmitted it. It protects your bucket and your parser, not bandwidth.

### GuardDuty Malware Protection for S3

**Applicable, cheap at your scale — but it does not gate anything by itself.** `SOURCE`

- GA 2024-06-11; GovCloud added March 2025. Same-Region and same-account buckets only; no cross-Region.
- **Scans all file formats** — no allowlist, so PDF/DOCX/CSV are in scope. Password-protected files may be **skipped**.
- Quotas (all non-adjustable): max object size **100 GB**; max extracted files **100 000**; max nesting depth **100**; max protected buckets **25 per account per Region**. The quota text carries an explicit zip-bomb hedge: *"S3 objects with an extremely high compression ratio between the S3 object size and the extracted content size may be subject to limits even if the extracted files are below this quota."*
- **The scan is asynchronous and does not block object availability.** It is triggered by an EventBridge object-created notification *after* the write succeeds; GuardDuty then downloads the object over PrivateLink, scans it in an isolated no-internet VPC, and deletes its copy. **The object is readable before the scan completes.**
- Results surface as an object tag `GuardDutyMalwareScanStatus` ∈ {`NO_THREATS_FOUND`, `THREATS_FOUND`, `UNSUPPORTED`, `ACCESS_DENIED`, `FAILED`} (**tagging must be enabled before upload** — enabling it afterwards means no tag is ever added), plus an EventBridge event, plus a finding only if a detector ID exists.
- **Therefore you must build the gate.** The documented pattern is tag-based access control: deny `s3:GetObject` unless `GuardDutyMalwareScanStatus = NO_THREATS_FOUND`. Treat any non-`NO_THREATS_FOUND` status as "do not parse" — not just `THREATS_FOUND`.
- Delivery is **at-least-once**: *"you might receive multiple scan results for the same object… You're billed only once for each scanned object."* Your consumer must be idempotent.

**Pricing** (us-east-1, read 2026-12-09): **$0.09 per GB scanned** (reduced from $0.60 effective 2025-02-01). The per-object component is **$0.215 per 1,000 objects** — note this is **derived from the page's worked example** (350 GB + 4,000 uploads = $32.36 = 350×$0.09 + 4×$0.215), not quoted as a standalone rate; present it as derived. **Free tier** (not a trial): 1,000 requests and 1 GB scanned per account, per Region, per month. Extra costs outside the free tier: S3 object tagging, GuardDuty's own S3 GET/PUT calls, and **EventBridge ingestion of the S3 opt-in events** — that last one scales with upload *count* and is the one people forget. `SOURCE` / `VENDOR`

**Verdict for a course project:** at student-scale volume this lands inside or near the free tier, so it is cheap to demonstrate. But it is a detection control with asynchronous semantics, not a parser safeguard, and it does nothing about the resource-exhaustion class that is your actual threat. Add it for completeness, not for protection.

---

## Q9 — Prioritised hardening checklist (2–4 hours)

Ordered by risk reduced per minute spent.

| # | Action | Time | Why |
|---|---|---|---|
| 1 | **Bump `pypdf` to 6.21.4** (or 7.3.1) | 10 min | Clears all 26 advisories, 16 of them on your path. Nothing else comes close. Pure Python, no new system deps. |
| 2 | **Bump `lxml` to 6.2.1** and pin it explicitly | 10 min | python-docx's floor is `lxml>=3.1.0`; resolution won't do it for you. 6.2.0 is **not** sufficient. |
| 3 | **Do not install Pillow** (`pip install pypdf`, no extras); if forced, `Pillow>=13.0.0` | 5 min | Removes 214 advisories from the tree at zero functional cost. |
| 4 | **Wrap all parsing in the `multiprocessing` + `setrlimit` harness** (Q6 #1) | 60–90 min | The only mechanism that actually bounds CPU and RAM. Infinite-loop CVEs will keep coming. |
| 5 | **Magic-byte sniff + extension agreement check** (Q7) | 30 min | Stdlib only. Rejects disguised types and plain ZIPs before any parser runs. |
| 6 | **Streaming zip cap before `docx.Document()`** (Q5) | 30 min | The measured 22× amplification is on *benign* input; hostile input is unbounded. |
| 7 | **Byte cap on extracted text via `visitor_text`** + `csv.field_size_limit(65536)` | 20 min | pypdf has no output cap; the model is downstream of this. |
| 8 | **Task definition: `readonlyRootFilesystem`, `user`, `capabilities.drop: ["ALL"]`, container `memory`, lower `nofile`** | 20 min | Pure configuration. Remember a writable `TMPDIR` volume for Starlette's spool, since `tmpfs` is unavailable. |
| 9 | **Size bound at ingress** — ALB/middleware byte counter, or presigned POST `content-length-range` | 20 min | Starlette does not bound file parts. Must live above the endpoint. |
| 10 | Lower `pypdf.filters.*` constants from 75 MB to your real ceiling | 10 min | Module-level, officially patchable. Defence in depth behind #4. |

Items 1–3 are twenty-five minutes and remove more risk than everything else combined. If the time box collapses, do those.

### Controls commonly assumed to work but do not

- **An extension allowlist.** `report.pdf` is a client-supplied string with no relationship to the bytes. So is `Content-Type`. Starlette passes both through unvalidated.
- **Trusting `Content-Length`.** A request header. And in FastAPI the body is already fully buffered to a `SpooledTemporaryFile` before your handler runs.
- **`try/except` around the parser.** This is the big one. It converts a raised exception into a 500 — it does **nothing** about CPU burn, memory growth, or an infinite loop. `except Exception` never fires on CVE-2026-113794 or CVE-2026-119203, because they never raise; they just never return. Bounding resources requires a kill mechanism, not an error handler.
- **A thread + `concurrent.futures` timeout.** Measured: Python cannot kill a thread. The timeout stops *you waiting*; the worker keeps a core pegged. One malicious PDF per worker, permanently.
- **`SIGALRM` in a request handler.** Measured: `signal.signal()` raises `ValueError` off the main thread, which is exactly where FastAPI runs sync endpoints — and it cannot interrupt an in-flight C call anyway.
- **Starlette's `max_part_size`.** Measured from source: it applies **only to non-file fields**. File parts have no size check at all.
- **Checking `ZipInfo.file_size` before extracting.** It comes from the central directory (`zipfile/__init__.py:1581`) and is attacker-controlled. Useful as a cheap pre-filter against honest archives; worthless alone.
- **Expecting `zipfile` to catch zip bombs.** It has no ratio guard. Its one bomb check is for *overlapped entries*.
- **Adding `defusedxml`.** Dormant since 2021, its own README deprecates the lxml shim, and python-docx already sets `resolve_entities=False` in both of its parsers — stronger than lxml's default.
- **`pip-audit` / Dependabot as your lxml tripwire.** Measured: the four 2026-11-27 lxml advisories are repository-level only and return 404 from both the OSV and GitHub advisory APIs. LP#2165901 has no advisory record at all. **Read lxml's `CHANGES.txt` on upgrade.**
- **`etree.LIBXML_VERSION` as proof of patch status.** Verified by downloading the aarch64 wheel: lxml backports libxml2 security fixes without changing the version string. 6.1.1 and 6.2.1 both report 2.14.6.
- **GuardDuty as a gate.** The scan runs *after* the object is written and readable. Without a tag-based-access-control policy it blocks nothing.
- **`readonlyRootFilesystem` alone.** Starlette spills uploads >1 MB to disk; without a writable `TMPDIR` volume you break uploads rather than harden them. And `tmpfs` is unavailable on Fargate.
- **Container-level `cpu` as a throttle.** It is a relative share, not a hard quota — it will not contain a runaway parser on an otherwise idle task.

---

## Declared gaps

1. **Whether `resolve_entities=False` (python-docx's setting) is exposed to lxml's LP#2165901 external-parameter-entity defect.** The changelog describes the default as `resolve_entities="internal"`; python-docx uses `False`. GHSA-59qx-3jjv-x996's 6.2.1 note says the 6.2.0 fix *"did not cover parsers with `resolve_entities=False`"*, which suggests that configuration is not automatically safe. Settling it needs an XXE-shaped test document, which is out of scope here. **Could not confirm from primary sources.** Mitigating argument (`DERIVED`, not verified): python-docx leaves `load_dtd=False` and `no_network=True`, so the external DTD subset is not loaded and network fetches are blocked — any residual exposure would be local `file://` reads only. Upgrading to lxml 6.2.1 closes it regardless, so the gap does not change the recommendation.
2. **Lower version bounds for GHSA-59qx-3jjv-x996 and GHSA-27mw-m39x-fm32.** Both advisories' "affected versions" field reads only `6.1.3`, while the code paths exist in 6.1.1. Marked "probably/likely affected" above rather than asserted.
3. **The HTTP status and error code S3 returns on a `content-length-range` violation.** The AWS page that documented `EntityTooLarge` / `EntityTooSmall` is no longer served, and the current S3 API Reference TOC contains no POST Policy or POST Object page. I did not want to quote a status seen only on third-party sites. Related: **two URLs in the brief are dead** — `sigv4-HTTPPOSTConstructPolicy.html` and `RESTObjectPOST.html` both now redirect to the S3 API Reference welcome page. Don't cite them in a submitted report; a grader will click them.
4. **GuardDuty Malware Protection for S3 end-to-end scan latency.** No figure is published. No number should appear in the report.
5. **Whether a signed `Content-Length` on a presigned PUT actually bounds uploaded bytes per AWS.** It follows from SigV4 header-signing semantics but AWS documents it nowhere; presented as inference, not as a vendor statement.
6. **Enforcement of Fargate `ulimits` other than `nofile`.** AWS documents a Fargate-specific default and range for `nofile` only, and says all other limits "use the default resource limit values set by the operating system". Whether `nproc`/`cpu`/`fsize` are actually enforced on Fargate is unconfirmed — which is a further argument for `setrlimit` in your own child process rather than task-definition ulimits.
7. **A current region-by-region availability list for GuardDuty Malware Protection for S3.** The GuardDuty regions page carries no feature-specific exclusion table. Safe phrasing: "available in Regions where GuardDuty is available, including GovCloud (US) since March 2025."
8. **`puremagic` / `filetype` behavioural detail** — their exact return shapes, confidence values, and OOXML handling were not tested; neither is installed and the Q7 recommendation deliberately avoids depending on them. Version, licence, release date and dependency status *are* confirmed from PyPI metadata.
9. **Your "~0.02 s/page measured" figure** is taken as given; I did not reproduce it, and it will change with the version bump in item 1.
10. **`RLIMIT_AS`/`RLIMIT_CPU` behaviour was verified on macOS only** (where `RLIMIT_AS` is rejected outright). Linux/Graviton enforcement is expected but not measured here — worth a five-minute check in the container before relying on it.

---

# ADDENDUM — 2026-12-09, after delivery

A late research thread **closed declared gap 8** and surfaced one correction. **No recommendation
changes; two get stronger.**

## B1. ❌ Correction — the PDF 1024-byte rule is NOT in ISO 32000-1

ISO 32000-1:2008 clause 7.5.2, verbatim: *"The first line of a PDF file shall be a header consisting
of the 5 characters `%PDF–` followed by a version number of the form 1.N."* A full-text search of the
756-page standard finds **"1024" exactly three times, none about the header** — the relevant one is
Annex F.3.3, about the *linearization parameter dictionary*. **The standard grants no tolerance for
junk before `%PDF-`.** `SOURCE`

The 1024-byte tolerance is an **Adobe implementation note**: PDF Reference 1.7, **Appendix H, note 13**
under §3.4.1 — *"Acrobat viewers require only that the header appear somewhere within the first 1024
bytes of the file."* And **note 14, which people forget**: *"Acrobat viewers also accept a header of
the form `%!PS−Adobe−N . n PDF−M . m`"* — **a legitimate PDF can start with `%!PS`.** Note 18 gives
the matching tolerance for `%%EOF`. `SOURCE`

> **Report wording:** *"the spec says byte 0; Acrobat tolerates anywhere in the first 1024 bytes and
> also accepts a `%!PS-Adobe-` header."* **Cite Appendix H, not the ISO standard, for the 1024 figure.**
> Requiring `%PDF-` at offset 0 remains right — it matches both ISO 32000-1 and pypdf's `strict=True`.

⚠️ **The sniffer and the parser disagree in both directions.** 512 bytes of junk then `%PDF-` is
*rejected* by the sniffer but **parsed** by pypdf under default `strict=False` (it locates the
document from `startxref`/`%%EOF` at the tail). Conversely `%PDF-1.7` followed by a ZIP or HTML
payload is *accepted* by the sniffer. Setting `strict=True` makes them agree — **at the cost of
GHSA-4vqv-7265-gm2w, which is strict-only.**

## B2. ✅ Gap 8 closed — and it turns the stdlib recommendation from preference into evidence

| | PDF | DOCX vs ZIP/XLSX/PPTX | CSV | TXT |
|---|---|---|---|---|
| **libmagic** (python-magic) | yes | yes, but needs **≥10–16 KiB** buffer | yes, real RFC-4180 parser | yes |
| **puremagic** | yes | ❌ **no, not from an in-memory buffer** | no | no |
| **filetype** | yes | yes, from a bare buffer | ❌ no | ❌ no |

- 🚨 **puremagic's OOXML logic is unreachable for our use case.** `puremagic/main.py` gates the deep
  scan on `if filename and os.path.isfile(filename)` — in `magic_string`, `magic_stream` *and*
  `perform_magic`. **For an in-memory upload it never runs `zip_scanner.py`** and falls back to a
  static table where the 4-byte `504b0304` signature has **38 tied rows** (.docx/.xlsx/.pptx/.zip/
  .jar/.xpi…). `from_string(docx_bytes)` returns **an arbitrary member of that group.** `SOURCE`
- ⚠️ **puremagic's "confidence" is not a probability** — it is signature length in bytes ÷ 10, capped
  at 0.8. Worse: **a supplied filename extension overrides it to 0.9.** **Never pass a user-controlled
  `filename=` into puremagic in a security check.**
- **`filetype`** does discriminate DOCX from a bare buffer (`OfficeOpenXml.match_document` reads the
  entry name at offset `0x1E`, scans up to four more local headers) but supports **no CSV and no
  TXT**, returning `None` — **indistinguishable from "unknown binary"**. Its README says 261 bytes;
  the source says `_NUM_SIGNATURE_BYTES = 8192`.
- **libmagic** keys on ZIP **entry-name prefixes** (`magic/Magdir/msooxml`), not on
  `[Content_Types].xml` contents. **Its "at least 2048 bytes" advice is insufficient for OOXML** —
  `word/document.xml` can sit past 2 KiB.

> ⭐ **Net: the 15-line stdlib check in Q7 is strictly stronger than all three.** It reads
> `[Content_Types].xml` *contents* rather than guessing from entry names, needs no file path and no
> system package, and hands you the member list for the zip-bomb and traversal checks.
> **That recommendation is now evidence-backed rather than merely preferred.**

**Correction to Q7's own table:** python-magic 0.4.27 was called stale on its 2022-06-07 release
date. More precisely — the **repo is actively maintained** (last commit 2026-12-07); the **release**
is stale. HEAD has a per-instance lock making `from_buffer` thread-safe, where 0.4.27's README still
says sharing a `Magic` across threads *"will fail"*. **`filetype` is the genuinely dormant one.**

🐧 **Debian gotcha for the ARM64 image:** trixie and forky ship **`libmagic1t64`, not `libmagic1`**.
`apt-get install libmagic1` resolves on trixie/arm64 only via `Provides: libmagic1 (= 1:5.46-5)` —
verified against the real `dists/trixie/main/binary-arm64/Packages.gz`. It also pulls
`libmagic-mgc`, whose absence gives *"could not find any magic files!"*. Alpine's package is
`libmagic`. ❌ **`python-magic-bin` is unusable:** 0.4.14 from 2017, wheels for
`macosx_10_6_intel`/`win32`/`win_amd64` only — **no sdist, no manylinux, no arm64.**

## B3. libxml2 — measurements confirmed against the v2.14.6 tag, plus three facts

| Limit | Default | With `huge_tree=True` |
|---|---|---|
| `XML_MAX_TEXT_LENGTH` | 10 MB | → 1 GB |
| Element nesting depth | 256 | → 2048 |
| `XML_MAX_NAME_LENGTH` | 50,000 | → **10 MB** (not 1 GB) |
| `XML_MAX_LOOKUP_LIMIT` | 10 MB | → 1 GB |
| Entity nesting depth | 20 | → 40 |
| `XML_MAX_DICTIONARY_LIMIT` | 100 MB | → **0, unbounded** |
| **Entity amplification guard** | 1 MB free, then **5×** | ⭐ **unchanged — not disabled** |

1. ⚠️ **The amplification factor default is 5, not ~10** (`XML_MAX_AMPLIFICATION_DEFAULT 5`). The rule
   in `xmlParserEntityCheck`: free pass up to 1 MB of expansion, after which expanded size may not
   exceed **5× bytes consumed**, with a **20-byte fixed cost per entity reference** to defeat
   many-tiny-entities attacks, saturating arithmetic throughout.
2. ⭐ **`huge_tree=True` does NOT disable the amplification guard** — `xmlParserEntityCheck` never
   consults `ctxt->options`. **So `huge_tree` is not by itself a billion-laughs enabler.** It *does*
   raise entity nesting 20→40 and remove the dictionary cap, so it still widens the
   memory-exhaustion surface. **Still never set it — just don't justify that on billion-laughs grounds.**
3. **`XML_PARSER_MAX_DEPTH` no longer exists in 2.14.6** — only a legacy `#define xmlParserMaxDepth 256`.
   Depth is an inline `(options & XML_PARSE_HUGE) ? 2048 : 256` ternary in `xmlParseElementStart`.
   **Don't name the old constant.**

## B4. Small improvement to the sniffer

Per PKWARE APPNOTE.TXT §4.3.7 / §4.3.9.3 / §4.3.16 / §8.5.3 / §8.5.4, the leading ZIP-family markers
are `PK\x03\x04` (normal), `PK\x05\x06` (end-of-central-directory, no entries), `PK\x07\x08`
(spanning marker or mid-stream data descriptor), and **`PK00`** (`50 4B 30 30`, temporary spanning
marker). **A real DOCX always begins `PK\x03\x04`.**

```python
    if head[:4] == b"PK\x03\x04":
        ...                                   # DOCX path, unchanged
    if head[:4] in (b"PK\x05\x06", b"PK\x07\x08", b"PK00"):
        return None                           # empty / spanned / split archive
```

## B5. Filename handling — two caveats to state rather than imply

- ⚠️ **`secure_filename`'s Windows device-name guard is gated on `os.name == "nt"`**, so **in a Linux
  container it never fires**: `CON.txt`, `NUL`, `LPT1.csv` pass through, including superscript
  aliases (`COM¹`). **The stdlib sanitiser in Q7 doesn't handle these either** (verified: `CON` →
  `CON`). Cosmetic given the store-under-UUID recommendation — **but say so rather than implying coverage.**
- **`secure_filename` returns `""`** for `"."`, `".."`, `"中文.pdf"`, `"___"` — its docstring warns
  *"This may produce an empty string if nothing in the filename could be safely preserved"*, and
  `os.path.join(UPLOAD_DIR, "")` then **yields the directory itself.** The Q7 sanitiser substitutes
  `"upload"` in all four cases (verified).
- Werkzeug 3.1.9 pulls exactly one transitive dep (MarkupSafe) — no Flask/Jinja2/click — so taking it
  standalone is defensible; it is still ~20 lines of stdlib.
- ⚠️ **`os.path.basename` alone is misleading as a first defence:** on POSIX,
  `os.path.basename(r"..\..\etc\passwd")` returns the string **unchanged**. The Q7 sanitiser composes
  `posixpath.basename(ntpath.basename(...))` to close exactly that.

## B6. Revised declared gaps

**Gap 8 is CLOSED**; the libxml2 constants are now **sourced** rather than merely measured.
Still open, unchanged: (1) whether `resolve_entities=False` is exposed to lxml LP#2165901 — upgrading
to 6.2.1 closes it regardless · (2) lower version bounds for GHSA-59qx-3jjv-x996 and
GHSA-27mw-m39x-fm32 · (3) the S3 `content-length-range` violation error code, **plus two dead URLs
that must not be cited** · (4) GuardDuty scan latency · (5) whether a signed `Content-Length` on a
presigned PUT bounds bytes per AWS docs · (6) Fargate `ulimits` other than `nofile` · (7) GuardDuty
S3 regional availability · (9) the ~0.02 s/page figure · (10) rlimits verified on macOS only.

**Two new minor gaps:** which Acrobat version dropped the 1024-byte header window (PDF Association
and Datalogics say it was removed — **could not confirm from primary sources**), and whether
`python-magic-bin` was ever formally deprecated (PyPI makes no such statement; "unmaintained" is
inferred from nine years without a release).
