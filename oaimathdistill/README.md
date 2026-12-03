# Processing and synthesis code

This directory contains the project's Python package. It inventories native LaTeX and constructs mathematical training candidates through configurable methods.

## Source extraction

Run from the project root with Python 3.11 or later. The extractor uses only the standard library:

```sh
python3 -B -m oaimathdistill.extract_sources \
  --source-root math \
  --output-dir data/extracted/native-text \
  --extract-text
```

Use a fresh output directory for each run. Omit `--extract-text` for a source inventory without file contents. Native `.tex`, `.bib`, `.sty`, and `.cls` sources are exported as JSON bundles with per-file text, byte hashes, and source revision. TeX files are not merged or executed, and non-text assets are not copied.

The output contains `inventory.jsonl`, `coverage.json`, and `<kind>/<name>/latex_sources.json` for artifacts with native source. Coverage format version 2 records `source_bundles_written`, `source_files_preserved`, encoding issues, and `skipped_no_native_source`. Skipped records have no output directory. Original PDF paths remain inventory references; PDFs are not read, converted, or copied.

Source availability does not establish mathematical correctness or training value. Withdrawn and unlisted artifacts retain their original status and require a separate inclusion decision.

## Mathematical data generation

Python 3.11+ and the standard library are sufficient. The project sends HTTP requests to an OpenAI-compatible Chat Completions endpoint or the OpenAI Batch API. Python reads native source material before building requests.

The default uses [subsection tasks through the official DeepSeek API](../configs/generation/default.toml): `kind = "chat"`, `model = "deepseek-flash"`, thinking enabled, and `reasoning_effort = "high"`. Provide `DEEPSEEK_API_KEY` through the environment. Generation and review use independent requests; returned reasoning and raw streaming events are retained separately from student training messages.

The default selects the first 1,000 retained corpus units, applies six methods per unit with at most one candidate per method, and uses concurrency 3. It supplies the selected native TeX and configured introduction as fragment input without file/search tools. Each request uses streaming and a 32,768-token output ceiling including thinking. The 600-second timeout covers blocking network operations, not an entire streaming request. This gives 6,000 construction jobs and at most 12,000 HTTP model requests when every task returns one candidate. Empty results skip review. Automatic retries are disabled, and three consecutive execution failures stop the run. Counts and the failure guard are not monetary limits. The default output is `runs/deepseek-api-first-1000`.

The [API fragment example](../configs/generation/chat-fragment.example.toml) uses the same DeepSeek settings for supplied text. The [Batch example](../configs/generation/batch.example.toml) selects one corpus unit and runs all six methods through OpenAI Batch.

```sh
python3 -B -m oaimathdistill.generation list
python3 -B -m oaimathdistill.generation preview --summary
python3 -B -m oaimathdistill.generation run --output runs/my-first-generation
python3 -B -m oaimathdistill.generation export runs/my-first-generation
```

`preview` and `run` use `configs/generation/default.toml` when `--config` is omitted. `preview --summary` shows corpus selection and method counts, then the first 20 resolved jobs and their character counts, input/method/form, generation and review backends, model and thinking settings, timeouts, concurrency, candidate limit, output-directory state, and a bound on application calls before retries for the built-in methods. Zero candidates can reduce the actual calls. The bound counts model requests before retries. Custom methods determine their own calls. An existing output with a different fingerprint is marked `fingerprint_mismatch` and requires a fresh `--output`.

Summary mode omits prompt rendering and caps displayed job rows at 20; all selected jobs are retained. Omit `--summary` to inspect the complete first prompt and output schema of every job as JSON. Redirect a large full preview to a local file if needed. Seed lines use a fixed placeholder during preview; preview never draws random seeds. Preview resolves inputs and validates configuration without making model calls or writing run files. Multi-step methods identify later stages. An external method without `preview` shows a notice instead of executing `generate`.

### Where to adjust behavior

| Change | Configuration or code |
| --- | --- |
| Input passage | `[[sources]]`: literal `text`, or a `path`. TeX defaults to complete subsection units. Use `units = [1, 3]` to select them, or explicit `ranges` for a manual fragment. |
| Corpus window | `[[sources]]`: `manifest`, zero-based `offset`, and positive `limit`. The default uses offset 0 and limit 1000 before method expansion. |
| Unit granularity/size | `unit = "subsection"` (default), `"section"`, or `"file"`; optional `max_chars` rejects oversized inputs without truncating. |
| Method selection | `[[methods]]`: `name`, `sources`, optional distinct `id`, and `enabled = false` to disable an entry. |
| Number and reading form | `params.count` is an upper bound; `params.form` is `qa` or `explanation` for reading. |
| Topic, emphasis, or other instructions | Additional `params` are serialized into the method prompt, for example `focus = "assumptions"`. |
| Model/API | Named `[backends.NAME]` tables, then `[generation].backend` and `[review].backend`. |
| Sampling/provider options | `model`, `temperature`, `max_tokens`, `token_field`, or `extra` for provider-specific fields. |
| Prompt wording or review rubric | `[prompts]` maps prompt names to editable English files; templates are in `generation/prompts/`. |
| Prompt variation | `[run].prompt_seed = true` adds and records one fresh random string per real call; set false to disable. |
| Job sequence | `[run].job_order = "source"` groups methods by material unit; `"method"` processes sources by method. |
| Concurrency and timeout | `[run].concurrency` limits online jobs. `timeout` sets each backend’s network timeout in seconds. |
| Output and resumption | `[run].output` or CLI `--output`; rerun an identical configuration to reuse checkpoints. |
| A new construction algorithm | Add a Python method file and register it with top-level `method_files`. |

Fixed configuration fields reject unknown keys and invalid types before running, including backend-specific settings. `params` and API `extra` remain extensible. Extra method parameters influence the prompt; they do not create new runtime behavior unless the method implements it. Put model sampling settings under the backend rather than method parameters. Configuration values must be JSON-compatible and finite; TOML date/time literals are not supported.

`run.concurrency` limits active online jobs (3 by default). Construction and review calls are sequential within each job and share the pool. Batch timing is managed by OpenAI.

### Methods and absence

| Method | Target |
| --- | --- |
| `local_proof` | A source-supported local proof with explicit premises. |
| `proof_completion` | A meaningful consecutive missing inference. |
| `proof_repair` | A flawed proof attempt and its complete diagnosis and repair, constructed in one call and reviewed separately. |
| `reading` | Comprehension QA (`form = "qa"`, default) or a connected explanation (`form = "explanation"`). |
| `reflection` | Grounded analysis of strategy, assumptions, or logical boundaries. |
| `exploration` | Motivated questions, connections, or conjectures with explicit uncertainty. |

`count` is a positive upper bound. Every method may return `{"candidates": [], "empty_reason": "specific reason"}`. Empty results are successful outcomes; the runner skips review when there are no candidates and does not generate replacements to meet a quota. With `count = 1`, each method uses at most two application calls: one construction and one independent review. A higher count keeps one construction request and reviews each returned candidate separately. Controlled variation is deferred.

### Inputs and configuration

TOML paths are resolved against `project_root`, which is relative to the configuration file. `source_root` defaults to `math`. A source has a unique `id` and a `mode`:

- `fragment`: provide `text`, or a native text `path`. A `.tex` path without explicit ranges defaults to `unit = "subsection"` and creates one source per complete unit. Non-TeX text files remain whole. Use `unit = "section"` for larger units or `unit = "file"` for the original complete file, including its preamble. Explicit `ranges = [[start, end], ...]` bypass automatic slicing; they are 1-based and inclusive, and noncontiguous ranges stay together as one identified fragment. A fragment can be a definition, example, discussion, or incomplete argument.

Paths inside the upstream tree must belong to a current-catalogue manuscript. PDFs, withdrawn manuscripts, summaries, and unlisted papers are outside this selection. Direct text and external local text files are accepted as user-supplied fragments with hashes and no invented attribution. Source files are read without executing TeX or expanding macros. Automatic heading units follow literal static includes while preserving original source files and line ranges.

Automatic units use literal `\subsection` headings; nested subsubsections remain in their parent unit. Authors sometimes divide a long proof into subsections. Those boundaries are preserved and `heading_environments` records any literal environments surrounding the selected heading. Such a unit may depend on earlier proof assumptions; select a larger unit or explicit context when necessary. A section without subsections remains a complete section. A document with no recognized headings falls back to its body. Parent introductory text is attached to its first child unit; other units do not automatically repeat it. Preambles and explicit `thebibliography` environments are excluded from automatic body selection. Comments, verbatim examples, escaped backslashes, and braced macro bodies do not create headings. Starred headings, optional short titles, and nested braces in titles are supported.

The reader resolves literal `\input`, `\include`, `\subfile`, `\import`, and `\subimport` paths. Upstream includes must remain within the selected manuscript's tracked native sources; external TeX inputs may include `.tex` files inside the entry file's directory tree. Missing, ambiguous, dynamic, escaping, and cyclic includes fail explicitly. Select the actual native body file when an entry point is a preamble or PDF assembly wrapper. `includeonly` and PDF assembly wrappers fail explicitly. This static reader does not evaluate macros, conditionals, or package-defined headings. Optional introductory context and literal reference links are described below; links do not retrieve cross-unit definitions or theorem statements. Units are material for generation; their titles do not certify self-contained mathematics. Source blocks retain complete original lines, so a boundary line containing adjacent TeX can appear in both neighboring units.

Use `units = [1, 3]` to select distinct 1-based unit numbers in document order. Omit it to use all resolved units from that source. Generated IDs are `<source-id>::0001`, and so on; selection metadata records the requested/actual unit kinds, title hierarchy, original index, available unit count, and input character count. Method `sources = ["paper"]` expands to every selected unit in that group; `sources = ["paper::0003"]` selects one resolved unit. Preview shows the expansion before any calls. Each unit-method pair is a separate job, so adding units increases the call budget.

For example, with an actual native TeX path:

```toml
[[sources]]
id = "paper"
mode = "fragment"
path = "math/preprints/PAPER/build/main.tex"
unit = "subsection"
units = [2]
# max_chars = 40000
```

No automatic character limit is imposed and units are never silently clipped. Optional `max_chars` rejects selected inputs above a raw-character limit, including attached context and rendered reference links for automatic TeX units; it is not a tokenizer estimate. Increase the limit, choose other units, or provide explicit ranges after inspection. `unit`, `units`, `max_chars`, `context`, and `repository_url` are rejected with literal text or explicit ranges. `units`, introductory context, and reference URLs require automatic TeX heading units.

Ranges must be a nonempty list of valid 1-based inclusive pairs, and their selected text must contain content. `ranges` requires a text-file path. File hashes are computed from the same bytes used to build each fragment.

For a corpus window, use a pinned native-source manifest instead of one file:

```toml
[[sources]]
id = "papers"
mode = "fragment"
manifest = "configs/sources/native-manuscripts.json"
unit = "subsection"
unit_policy = "configs/sources/native-unit-exclusions.json"
context = "section_intro"
context_max_chars = 8000
repository_url = "https://github.com/openai/math"
offset = 0
limit = 1000
```

The reusable manifest lists native body entry points for the pinned upstream revision. It contains 729 manuscript paths and an explicit exclusion with the missing-include reason for one additional manuscript. It contains source selection metadata, not execution logs. The loader checks the upstream revision, sorts manuscript IDs, follows document unit order, and applies the zero-based offset and unit limit before multiplying by methods. Therefore `limit = 1000` means 1,000 material units, rather than 1,000 method jobs. A smaller test can use `limit = 1`; a later batch can use `offset = 1000` and a fresh output directory.

The project default uses `mode = "fragment"` for this manifest. Each retained unit is a separate source containing the selected original text, configured section introduction, source positions, and reference links. The API sees only this supplied content; links do not fetch their target statements. Native-file candidates require nonempty citations, with at least one overlapping the focal unit. Supporting-introduction citations alone are rejected. The generator must include the prerequisites needed by the student or return no candidate when the supplied material is unsuitable.


Metadata records a 1-based `corpus_unit_index`, manifest path/hash/revision, paper and local unit information. A corpus index belongs to its manifest revision. For a completed run, retain its manifest, unit policy, ordered slice IDs, focal and supporting ranges, and export digest. Compare stable IDs and text hashes before selecting a continuation window after an upstream update. Manifest files are fingerprinted and rechecked during execution. Invalid or missing inputs fail explicitly; only declared exclusions are omitted. If a requested window is too large, preview reports insufficient units instead of silently shortening the batch. Automatic main-file discovery is not performed: update the curated entry points when changing the upstream snapshot. `max_chars` checks selected units; it never clips them.

### Unit curation, supporting context, and reference links

The default corpus configuration applies `unit_policy` before `offset` and `limit`. The pinned policy excludes 42 units: 28 navigation-only units and 14 wrappers whose required external verifier/data listing is not supplied by this reader. These are explicit source-selection decisions, not a minimum-length or title blacklist. Short proofs, conventions, substantive introductions, mathematical outlines, and mixed organization/conventions passages remain eligible. Original unit IDs and indices are retained; `corpus_unit_index` counts retained units and `corpus_raw_unit_index` also counts excluded units. Preview records the exclusions encountered before reaching the selected window.

The policy file identifies each excluded manuscript/unit with the original focal-text SHA-256, category, and English reason. It is revision-pinned and fingerprinted. A changed or invalid exclusion fails rather than silently removing a different passage. Edit the policy after inspecting source content; omit `unit_policy` in a custom manifest configuration to inspect all units. The policy targets `unit = "subsection"`; omit it when selecting whole sections or files. It does not modify upstream files or certify the mathematics of retained units.

`context` controls original supporting text for automatic TeX heading units:

| Value | Behavior |
| --- | --- |
| `"section_intro"` | Attach the enclosing section's original text before its first subsection, when nonempty and not already part of the focal unit. This is the project default. |
| `"paper_intro"` | Attach the complete first section if its literal title begins with Introduction or General Introduction. Do not repeat it for units already inside that section. |
| `"none"` | Attach no additional introduction. This is the loader default when a custom config omits `context`. |

Context is never summarized, silently truncated, or treated as a replacement for missing lemmas. It is labeled separately from the focal passage. Prompts require tasks about the focal passage and use shared context only for definitions, assumptions, and goals. Both parts retain original paths/ranges/hashes and are available for evidence checks; `focal_blocks`, `focal_text_sha256`, `context_policy`, and `context_blocks` distinguish their roles. Missing introductory context is represented by an empty context-block list. This does not retrieve every unlabelled convention, macro definition, or cross-unit dependency.

The project default sets `context_max_chars = 8000`. A longer introduction is omitted as a whole, with an explicit notice in the model/student input and `context_status = "over_budget"`; the focal passage remains intact. Metadata records the available context length and budget. Increase or omit this option to attach longer introductions, or use `context = "none"` without a context budget. The total `max_chars` guard still rejects oversized selected inputs rather than clipping them. For automatic units it counts selected raw material, location labels, and appended reference links, excluding teacher-only line prefixes and instructions. It is not a model token or full-prompt budget. `context_status` also distinguishes attached, disabled, and unavailable/already-present context.

Automatic TeX units also index common literal `\ref`, `\eqref`, `\cref`, `\Cref`, and citation commands. Internal targets record original files/lines. Bibliographic targets come from native `\bibitem` entries and literal brace-delimited BibTeX entries selected through `\bibliography` or `\addbibresource`; supplied DOI, URL, and arXiv fields are preserved as links. `repository_url` accepts an HTTPS GitHub repository URL and pairs it with the upstream revision to produce fixed source links. Direct text/range inputs retain their existing explicit-source behavior.

References are stored in each source snapshot and rendered into generation/review context for provenance. The appended reference-link list is not attached to student messages. Bibliography includes inside excluded environments or braced formatting groups are indexed without adding their text to the focal passage. Bibliography/reference files are hashed and checked for changes. Missing and duplicate targets are recorded as `unresolved` and `ambiguous`, respectively. An imported `\newlabel` stub is `external_label_only`, with a link to the stub; it does not resolve the companion theorem's actual source. Computed keys, bibliography string evaluation, parenthesis-delimited BibTeX entries, and custom reference macros are unsupported; no target is invented. The reader never follows web links or executes TeX. A resolved link establishes a native location, not that the cited result is true or that its content has been supplied. Essential missing mathematical context still requires an empty generation result or explicit source augmentation.

`[[methods]]` entries select a `name`, optional instance `id`, `sources`, and `params`. Omit `sources` to use every configured input. The same method can appear more than once with different forms or parameters; `enabled = false` disables an entry. For example:

```toml
[[methods]]
name = "reading"
id = "explain_selected_passages"
sources = ["my_fragment"]
params = {count = 2, form = "explanation"}
```

### Chat Completions API

Define a named `[backends.NAME]` table with `kind = "chat"`, `base_url`, and an explicit `model`. Select it in `[generation].backend`. `[review].backend` defaults to the same named backend and always sends a separate request. Set it explicitly to use a different model or provider. `api_key_env` names the environment variable carrying the credential. Use `extra` for provider-specific settings such as reasoning effort.

`proxy_mode = "direct"` disables application HTTP proxy discovery. `"system"` (the adapter default) uses environment and OS proxy settings and bypass rules. The supplied DeepSeek configurations use direct routing. Both modes remain subject to OS VPN and tunnel routing. Online HTTP request records include the selected route with proxy credentials omitted.

### OpenAI Batch API

Use [the one-unit Batch configuration](../configs/generation/batch.example.toml), or copy it and set the desired corpus window, methods, and OpenAI model. Batch requires the official OpenAI endpoint, a Batch-capable model, `stream = false`, and a credential supplied through `OPENAI_API_KEY` for the example. Online concurrency does not control the remote job queue. Batch has no automatic model retries or consecutive-failure stop guard.

```sh
python3 -B -m oaimathdistill.generation batch prepare --config configs/generation/batch.example.toml --output runs/openai-batch-example
python3 -B -m oaimathdistill.generation batch submit --config configs/generation/batch.example.toml --output runs/openai-batch-example
python3 -B -m oaimathdistill.generation batch collect --config configs/generation/batch.example.toml --output runs/openai-batch-example
```

`prepare` writes the first generation wave of JSONL files without accessing an API. Inspect the shard request counts and planned inputs before running `submit`. `submit` uploads and queues the current wave, saving file and batch IDs after each operation. Commands are resumable against the same configuration and output path. If the batch-creation response is lost, rerun `submit` to look for the recorded attempt via batch metadata. An unresolved submission stays pending for inspection.

`collect` checks submitted batch statuses, downloads terminal output and error files, and joins them by `custom_id`. Only candidates that pass local checks are queued for independent review. Empty results skip review. Collecting prepares the next wave locally; run `submit` again to send it. Repeat until `finished` is true. Built-in methods configured for one candidate use up to two waves. Additional sequential stages or multiple candidates can require more. Each collection rebuilds exports when a wave has been replayed. Only review-passed candidates enter `train.jsonl`.

Keep `batch-state.json`, `batches/`, and `run.json` with the results. They preserve the request JSONL, remote metadata, original output/error JSONL, and frozen source selection. Attempt records include request seeds, provider IDs, and exposed usage. A finished historical run can be re-exported with `export` using its saved results, regardless of its original generator. See [OpenAI's Batch API guide](https://developers.openai.com/api/docs/guides/batch) for provider requirements.

### Editable prompts and custom methods

Default English prompts live in `generation/prompts/`. Override them in a configuration without changing package code:

```toml
[prompts]
reading = "my-prompts/reading.md"
review = "my-prompts/review.md"
```

Built-in prompt keys are `system`, the six method names, and `review`. Set `[prompts].construction_checks` to override the shared construction checklist. Method parameters are included in the request. A prompt change requires a new output directory.

Add `method_files = ["path/to/method.py"]` at the top of a config, before TOML tables. A method file defines a unique lower-case `name`, `description`, and `generate(source, context, params)`. It returns the common candidate result. `preview(source, context, params)` is optional. The [example method](generation/example_method.py) demonstrates this interface; `python3 -B -m oaimathdistill.generation list --method-file oaimathdistill/generation/example_method.py` loads it without generating data.

Method files are ordinary trusted local Python code: import and custom `preview` code execute when loaded. Keep model calls and other side effects inside `generate`, using `context.call` so that trajectories and checkpoints are retained. Add a suitable custom review rubric through `[prompts].review` when the new method needs criteria beyond the existing ones. Registered method files are hashed; external helper modules that a plugin imports are not automatically fingerprinted, so keep the reproducible method logic in those registered files or explicitly record its additional dependencies.

Use `context.call(stage, prompt, schema, validator=...)` for each model call. A stable stage name gives a separate checkpoint; names beginning with `review_` are reserved for the runner. Custom methods can use multiple calls with distinct stage names; every built-in method uses a single `generate` stage. Calls return parsed JSON; supply a validator for additional semantics before checkpointing. The supported local JSON Schema subset is documented in `generation/core.py`. `context.generation_prompt`, `source.context_text` (teacher material with original line prefixes and provenance links), `source.student_context` (unmodified native text without appended links or line prefixes), `source.student_material` (that text plus its actual block records and effective policy), `source.check_evidence`, and `methods.common.check_result` provide reusable helpers. Custom methods control their own student instruction; use `source.student_context()` when attaching the supplied material. The runner automatically attaches that context for the built-in reading, reflection, and exploration methods.

Each model-produced candidate contains `instruction`, `answer`, `evidence`, `basis`, and `uncertainty`. Evidence entries contain `path`, `start_line`, and `end_line`. The runner checks locations against selected original files and fragment ranges, preserving raw file and excerpt SHA-256 hashes. Location validity does not establish that a citation entails the answer.

For `proof_repair`, one construction request anchors a true source claim, introduces a genuinely invalid local inference into a flawed attempt, and produces the complete diagnosis and repair. The student's instruction contains the target, necessary premises, and flawed attempt without disclosing the faulty step or correction. The assistant answer locates the first invalid step, explains why it fails, and proves that same target with a corrected argument. The definitions, allowed premises, and target outside the flawed attempt remain correct. If no suitable task can be completed from the available material, construction returns zero candidates with a specific reason. A weaker replacement conclusion or an explanation that the question is impossible does not count as a repaired proof. Separate review checks the finished pair against the student input and original source. These are model-level construction and review requirements, not a programmatic mathematics guarantee.

Generated instructions and answers allow LF or CRLF line breaks and reject other C0 control characters and DEL. They also reject repeated literal paragraph escapes such as `\n\n` or `\r\n\r\n` remaining in decoded text. Encode paragraph breaks as JSON newlines and JSON-escape literal LaTeX backslashes; a JSON `\t` escape becomes a tab rather than the beginning of `\times`. The runner rejects damaged text instead of globally unescaping it. Commands such as `\nu`, `\nabla`, and `\newcommand`, and native source whitespace remain intact. These checks do not establish that every formula is well formed.

### Outputs, review, and recovery

Each run contains:

| Artifact | Meaning |
| --- | --- |
| `run.json` | Effective project configuration, source snapshots, implementation hashes, CLI version, and run fingerprint. |
| `jobs/<id>/steps/<stage>/` | Per-call attempts and valid-response checkpoints; compact attempts contain one `artifacts.zip`. |
| `traces.jsonl` | Index of every generation/review call attempt, including failures and retries, with relative links to its artifacts. |
| `jobs/<id>/result.json` | Completed, empty, or failed job, including available candidates and reviews. |
| `candidates.jsonl` | All structurally accepted generated candidates, including rejected or unresolved ones. |
| `reviews.jsonl` | Separate model assessments and stated evidence scope. |
| `outcomes.jsonl` | Job statuses, empty reasons, and execution failures. |
| `train.jsonl` | Deduplicated conversations from completed jobs with passed model reviews and program checks. |
| `exclusions.json` | Content-bound local exclusions, with reasons and evidence scope; these override passed model reviews during export. |
| `summary.json`, `report.md` | Counts and the execution/evidence boundary. |
| `execution.json` | Running, finished, interrupted, failed, or stopped execution state and any consecutive-failure stop reason. |
| `recovery/state-*.json` | Original ownership and execution metadata preserved before explicit stale-state recovery. |

`run.artifacts` defaults to `"compact"`; use `"files"` for the older loose-file layout. A completed or failed attempt first saves its raw records normally, then packages them into one lossless ZIP archive. The archive manifest maps original logical filenames to payloads and SHA-256 hashes; byte-identical files share one payload. The archive is written atomically and verified against every original byte before loose copies are removed. A failed archive write retains the originals, and an interruption after publication can finish cleanup without rebuilding the archive. A hard kill can leave loose files, which remain readable.

Compact checkpoints contain the selected attempt, signatures, seed, and response hash. The response is read from that attempt's loose files or archive and verified before reuse. Historical checkpoints containing the result directly remain supported. There is no additional `generated.json`: original generation responses remain in call records, while `result.json` holds the task outcome and candidates. Training messages and their required context remain complete.

Inspect an attempt without extracting it or making model calls:

```sh
python3 -B -m oaimathdistill.generation artifact runs/example/jobs/JOB_ID/steps/generate/attempt-001
python3 -B -m oaimathdistill.generation artifact runs/example/jobs/JOB_ID/steps/generate/attempt-001 request.json
python3 -B -m oaimathdistill.generation artifact runs/example/jobs/JOB_ID/steps/generate/attempt-001 events.jsonl
python3 -B -m oaimathdistill.generation compact runs/example
```

`compact` uses the run lock, skips unfinished attempts, preserves original artifact bytes, and rebuilds their trace references. It does not change source/configuration identity, migrate checkpoint schemas, or invoke a model. Archive references in `traces.jsonl` have the form `jobs/.../artifacts.zip#request.json`. Python readers can use `generation.artifacts.read_reference(run_directory, reference)` for either layout.

Optional `run.stop_after_failures` is a nonnegative integer; the runner default `0` disables it, while the project configuration selects `3`. A positive value stops scheduling new jobs after that many consecutive task execution failures and waits for already-dispatched jobs, including their reviews, to finish. During this wait execution status is `draining`. It saves outputs and leaves unstarted work pending. Explicit interruption still closes active calls immediately. With concurrency above one, the order is completion order and other calls may already be active. Successful/empty tasks reset the counter, including candidates rejected by model review. Inspect the saved failure before resuming with `--retry-failed`; completed calls are reused. This is an execution stop condition, not a quota, token, or monetary limit.

Optional `run.call_retries` is the number of additional attempts allowed within a new call invocation; both the runner and project default use `0` (disabled). Set a positive value explicitly to permit additional paid attempts. Eligible failures include final-answer JSON parsing errors and failed output/schema/evidence checks. Output retries receive the concrete diagnostic and a reminder to ground the task in the actual focal unit or return no candidate. The original failed response stays intact; the runner never inserts a citation or changes a mathematical answer to pass a check. Every retry uses a new request and seed with separate artifacts. An ordinary empty result or a valid `rejected`/`needs_review` assessment ends that call without retrying. Authentication, quota, permission, unknown backend failures, source/configuration changes, storage errors, and user interruption do not trigger automatic model retries.

`run.retry_delay` is a finite nonnegative number of seconds, default `2`. The delay doubles for successive retries, capped at 60 seconds. `retry.json` records eligibility and whether another automatic attempt was scheduled. A successful corrective attempt's checkpoint retains its feedback and exact request signature for no-call recovery. Failed stages from an earlier process still require explicit `--retry-failed`; that starts a fresh invocation with the configured retry allowance. The task failure guard counts a job only after its call retries are exhausted. Retries can incur additional provider usage, including when a previous connection failed after a remote request was accepted.

Retry feedback follows the call's role. Generation may return an empty candidate list; a review must assess the unchanged candidate and return its review status, reasons, and evidence scope.

### Random prompt seeds

`run.prompt_seed` defaults to `true`. Each real `context.call` attempt receives a newly generated 32-character hexadecimal string, appended as `Random seed: <string>` on its own prompt line. This applies to generation, custom intermediate stages, and independent review requests through every backend. The generation prompt treats it as a cue to vary supported topics, task wording, or reasoning steps; correctness and grounding requirements stay the same. Review criteria remain unchanged. The prompt instructs the model to keep the seed out of student messages; a response that copies a current construction seed into an instruction or answer is rejected before checkpointing. The seed is not a provider numeric decoding parameter or a guarantee of output diversity.

Online seeds are created and saved before invoking the backend in `request.json` and `trace.json`. A successful checkpoint records its seed and exact request signature; candidate metadata retains `generation_seeds` by stage and `review_seed`. Empty and failed jobs retain attempt-level seed records too. `traces.jsonl` exposes each attempt's seed and request signature. Batch preparation derives a unique seed per request from a random run ID and its `custom_id`, allowing exact request reconstruction during collection.

Completed checkpoints resume with their original seed and response without new randomness or model calls. A failed step retried with `--retry-failed` is a new request with a fresh seed, while its completed prerequisites keep their seeds and every earlier attempt stays available. Seed/request inconsistencies in a checkpoint are rejected. A fresh output directory permits a new run with new seeds; code, source, prompt, and configuration identity remain separate from attempt randomness. Preview uses a fixed placeholder and writes no seed files. Set `prompt_seed = false` to disable this feature.

### Generation and review trajectories

Every model call, including intermediate construction stages and separate review requests, gets an `attempt-NNN/` directory. The following are logical filenames inside `artifacts.zip` in compact mode, or ordinary files in files mode. While a call is running they are ordinary files, so a hard interruption retains the available partial output. The records include:

- `request.json`: the exact seeded prompt, output schema, backend name, random seed, stable base signature, and actual request signature.
- `trace.json`: purpose (`generation` or `review`), backend kind, request signature, UTC start/end times, elapsed seconds, and application status. A hard process kill may leave status `started` and no end time.
- For Batch, `batch_receipt.json` connects the attempt to the raw provider row in `batches/`. Attempt timestamps cover local replay.
- For online API requests, `http_request.json` and `http_response.json`, or `http_error.txt` for HTTP errors. The complete returned JSON is retained, including provider-specific fields and any returned reasoning content or summaries. Authorization headers are not saved, and the configured credential is redacted from stored HTTP responses/errors.
- If HTTP framing ends early, `http_partial_response.bin` and `http_transport.json` retain the received bytes and diagnosis. A response is recoverable without another request only when its complete JSON contains a finished choice and consistent final token usage; truncated JSON remains a failure with unknown completion and usage.
- API backends may set `stream = true`. Raw events are flushed to `http_response.sse`, with `stream-progress.json` providing progress. `http_response.json` is an explicitly labelled assembly of returned deltas. A final choice, consistent usage, and the SSE `DONE` marker are required; truncated streams fail without automatic transport replay. Completed generation checkpoints may be reused across this framing change, with their original provenance retained.
- `response.json` for parsed results, `usage.json` when the response reports usage, and `error.json` for failed/interrupted calls. A valid response also gets a stage-level `checkpoint.json`.

Trajectory retention is always enabled for both generation and review. Only content actually exposed by the backend can be recorded; these files do not imply access to hidden internal reasoning. Trajectories remain separate from the student `messages` export and can later be processed explicitly for another training format.

The runner writes `traces.jsonl` at normal completion, at a configured consecutive-failure stop, and when `export` or `compact` is invoked. Its rows identify the job, source, method, stage, backend, attempt, status, and the checkpoint selected for reuse. Artifact references are relative to the run directory, with `#logical-filename` for archived records. If a run was interrupted, its per-attempt records remain available; `export` rebuilds the index without model calls. Older runs can be indexed without changing their raw bytes: missing lifecycle metadata stays unknown, while checkpoints/errors establish the recorded application outcome. An application failure can still contain a useful model response; inspect the raw artifacts before deciding to retry.

### Export and recovery

The exported `messages` contain only the student task and intended answer. Metadata records source, method, reading form in `params`, fingerprint, checks, and review. A flawed proof appears in the student's correction task, not as a positive assistant target. Exploration is reviewed for grounding, motivation, and uncertainty rather than requiring its open ideas to be proved.

Export rechecks generated instructions and answers, including historical records. Control-character violations fail `generated_text_controls`; controls or literal paragraph escapes fail `generated_text_format`. Invalid text stays in `candidates.jsonl` and is excluded from `train.jsonl`, even if its saved model review passed. Saved per-job results and raw backend artifacts are not rewritten.

If inspection finds an error after model review, record a local exclusion and rebuild the export without model calls:

```sh
python3 -m oaimathdistill.generation exclude runs/example 'exploration-JOB_ID#0' \
  --reason 'A one-step zero increment does not establish permanent trapping.' \
  --evidence-scope 'An admissible two-step counterexample to the claimed invariant.'
python3 -m oaimathdistill.generation export runs/example
```

`exclude` records the candidate's messages/construction hash, the run fingerprint, reason, evidence scope, and timestamp in `exclusions.json`. It preserves the candidate and its original review. Run `export` to apply the decision to existing training files. Exclusions from another run, changed excluded content, or missing referenced candidates fail export explicitly. Corrected content needs an explicit new assessment; changing an old candidate in place does not silently remove its exclusion. Removing an exclusion is a deliberate edit to this local file, followed by export.

Each derived candidate has an `export_decision`. `summary.json` distinguishes original `review_statuses` from `candidate_export_statuses`, and records hashes of the current export-check implementation and exclusions. A model `passed` label is therefore retained as evidence even when later checks exclude the sample. Review prompts require checking the preservation needed for invariants and permanent behavior, including auxiliary state and admissible counterexamples. These instructions improve the review criteria; they cannot guarantee that a model finds every mathematical error.

### Student input without search

Student tasks must be answerable from the user messages and routine mathematical background, without browsing, retrieval, filesystem access, or hidden metadata. If a task needs a specialized definition, theorem, lemma, bound, or comparison from a reference, its actual mathematical content and applicable conditions must be supplied. A title, author/year, citation key, theorem number, or URL is not a substitute. Necessary supporting statements must be faithful to content actually available in the allowed native material; they must not disclose the requested proof or missing step.

Reading, reflection, and exploration include the complete supplied fragment in the student input. For automatic TeX units, that includes the configured introductory context. A narrow citation does not trim the supplied fragment.

Necessary additional source-supported statements belong in the generated `instruction` or cited supporting passages, with evidence for the ranges used. Proof methods put all necessary premises into `instruction` and never automatically attach the source proof. Reference keys and URLs already present in original native passages are preserved; the generated provenance-link list is not automatically added. Full references remain in metadata and generation/review traces. `meta.student_context` records the effective policy, actual attached source blocks, character count, and attached-text SHA-256. Proof methods record `instruction_only`; direct text has no file blocks.

Generation and review receive teacher material with original file line prefixes, including supporting introductions and statically included files. These are citation addresses, not new source content. Student excerpts retain their original text and whitespace. The generation prompt states the actual student-input contract, requests prerequisite verification before construction, and requires a concise fact-to-range mapping in `basis`. It permits zero candidates when a task is unsupported.

The current reader does not fetch linked papers or automatically extract their theorem statements. If the allowed material lacks content essential to a proposed task, generation must choose another supported task or return an empty result. The separate reviewer assesses actual student input, without filling gaps from the assistant answer, private construction notes, source-only content, bibliography metadata, or recalled external papers. Missing essential content is a rejection; unresolved sufficiency requires `needs_review`. Context sufficiency is a semantic model-review check, explicitly recorded as `not_programmatically_verified` in program checks, not a formal guarantee.

Every review prompt includes the candidate's cited native ranges with original line numbers, the focal source, and the actual student messages. Shared rules are role-neutral; an explicit generation/review task selects the output contract. Review checks student sufficiency, source fidelity, mathematical validity, and presentation in that order. It receives construction claims and a stage index, without repeating intermediate reference answers or presenting passed program checks as authority. Full intermediate responses remain in the saved trajectories. Complete formulas, relevant definitions, and source attribution remain semantic review requirements; line/range validation alone does not establish them.

This behavior applies to new generations. Exporting a historical run preserves its saved messages; it does not rewrite old candidates. Code/prompt changes require a fresh run directory as described below.

The same command resumes completed calls and jobs. Failed or uncertain stages left by an earlier invocation are not automatically restarted. Inspect their artifacts, then pass `--retry-failed` to attempt unfinished stages; completed earlier stages are reused. During a new invocation, `run.call_retries` controls the bounded automatic retries described above. Each attempt is preserved. There is no guarantee of exactly-once remote billing if a process dies after a request was accepted but before its response checkpoint was saved.

Changes to source content, method code, prompts, or configuration require a new output directory. `--output runs/new-name` selects one. The runner rechecks registered implementation/prompt files and the loaded configuration before and after model calls, rejecting changes instead of silently mixing versions under one fingerprint. Responses already received remain available for inspection.

To retain completed generation calls when repairing runtime behavior, explicitly
set `run.reuse_generation_from = "runs/prior-output"` in a new configuration.
The previous run must be inactive. Job parameters, source snapshots, generation
backend/model settings, exact request signatures, seeds, and response hashes must
match; changing runtime `timeout` or `idle_timeout` is allowed. A changed prompt
or schema fails reuse rather than silently regenerating. Completed reviews are
not imported: the new candidate receives a fresh independent review.

Imported checkpoints reference the original response archives in place and keep
their original seeds. Candidate metadata records `generation_call_origins` with
the original run fingerprint and hashed artifact references, while the candidate's
`run_fingerprint` identifies the current processing/review run. Original archives
must remain available and unchanged. This option reuses call steps; already
accepted jobs should be omitted from the new method/source queue to retain their
existing result without generating or reviewing it again. Preview reports how
many generation calls are available for reuse, without calling a model.

The same ownership lock covers generation, export, compaction, and exclusions. A small persistent `.run.guard` file provides OS locking; its inode is retained so competing writers cannot acquire different locks after a crash. `.run.lock` records the owner, host, operation, and unique token while an operation is active. OS ownership is released even after a hard exit, so a reused PID does not make a new-format lock appear active. Legacy numeric PID locks remain readable; active, foreign-host, malformed, or unverifiable owners are never automatically removed. Legacy PID liveness on Windows requires manual inspection.

Inspect current state and reconcile a verified stale writer explicitly:

```sh
python3 -m oaimathdistill.generation status runs/example
python3 -m oaimathdistill.generation status runs/example --recover-stale
python3 -m oaimathdistill.generation export runs/example
```

`status` is read-only. It reports an interrupted run when the stored status says running but its owner has stopped. `--recover-stale` preserves the original ownership and execution metadata under `recovery/`, marks an abandoned running state interrupted, and clears only a verified stale lock. Neither command starts model calls or relaxes the fingerprint check: code or prompt changes still require a new generation output directory. An unfinished job is distinguished from one that never started in export counts. Per-attempt traces retain their original lifecycle status; a hard exit can leave a raw trace marked started without an end time.

Ctrl-C terminates active CLI process groups and retains completed checkpoints. Closing the HTTP backend blocks subsequent requests; an in-flight HTTP request may still need to finish or reach its configured socket timeout before shutdown completes. After the writer stops, `export` can rebuild artifacts without starting a model request.

Source claims, model review, and independent mathematical checking remain distinct. Built-in program checks cover response shape, generated-text control characters, and source identity/locations, not a general proof verifier. No training benefit follows from a successful generation run.

Read source material from the pinned `math/` snapshot and write generated artifacts outside it. Preserve enough provenance to locate the original material and reproduce each transformation.
