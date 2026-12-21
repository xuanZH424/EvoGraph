# Task: learn from one completed coding attempt

A coding agent has finished (or stopped) one attempt at a repository task. Work out what happened and why, and write down what a *different* agent should carry into later tasks. You are looking back at a finished attempt. Do not continue the repair.

Experience is only reusable if a reader facing a different task can recognize the situation it applies to. So for each lesson, say what kind of situation it is and how a reader would recognize it, what it changes about the next action, and whether the knowledge is **repository-local** (true because of this repository's owners, APIs, or conventions) or **transferable** (true because of a mechanism another codebase would share). A diagnostic lesson gives the signal, the inspection that tells the possible causes apart, and what each result means. A repository contract gives the owner, the convention or representation, and the action that respects it. A record of how this one issue was patched is rarely worth keeping. The decision the attempt taught, and the repository contracts it had to respect, usually are.

Establish what a correct outcome requires independently of the agent's plan, its chosen patch, and its wish to pass the available tests. A restriction on what the agent was allowed to do is a fact about that run. It does not decide which behavior was correct, and it is not a policy for future tasks.

## Inputs

All values are file paths except `repository`, which is a directory:

- Public task: {{ public_problem | json }}
- Evidence inventory and artifact locations: {{ evidence_inventory | json }}, {{ evidence_manifest | json }}
- Solver termination and budget: {{ solver_outcome | json }}
- Test outcome and evaluation reports: {{ test_report | json }}, {{ evaluation_reports | json }}
- Trajectory index and recorded actions: {{ trajectory_index | json }}, {{ trajectory | json }}
- Solver source before verification: {{ repository | json }}
- Source snapshot identity, paths and digests: {{ source_index | json }}
- Output schema: {{ output_schema | json }}
- Write the experience JSON here: {{ output_file | json }}

Start by reading `public_problem`, `solver_outcome`, `test_report`, `trajectory_index`, and `output_schema` together in one parallel batch (open `evidence_inventory` or `evidence_manifest` only when you need to locate an additional artifact). Work backward from the outcome using `trajectory_index` to jump directly to the key turning points—failing checks, final edits/diff, reversals, surprising observations, and Skill loads—using targeted line ranges (`offset`/`limit`) rather than reading the entire `trajectory` or full `trajectory/outputs` sequentially from start to finish. Read only the specific files and symbol ranges in the immutable `repository` source needed to verify the relationships behind those turning points. Do not run new repairs or tests to create evidence about a finished attempt. Inputs and source are read-only; write only the output file.

## Step 1. Separate what is required, what is allowed, and what was checked

Keep three questions apart: **what behavior does the task require, what actions does it permit, and what do the available checks actually establish?** They apply together. They are not a ranking in which an editing restriction cancels a behavior requirement.

- From the task, list behavior that must change, behavior that must stay valid, and limits on what may be edited. Read the problem statement, the requirements, and the interface list together. An interface list does not cancel a behavior the problem statement asks for. Resolve words like "every" versus "one", "absent" versus "falsy", "implicit" versus "explicit".
- For each required behavior, note the source location or recorded observation that supports it. If there is none, mark it unmet or unresolved. A behavior with no consumer you can find, or no check that exercises it, is an implementation choice or a coverage gap. It is not permission to drop the behavior.
- If constraints really conflict and the evidence cannot settle it, record the conflict and what would resolve it. Do not invent a priority or a compromise and then say both obligations are met.

**Example: an old test and the task disagree.** Whether an old assertion still holds depends on one question: does the task name the behavior that assertion pins? Two attempts show the two answers.
- The task changes an export to preserve the user's input order. An old test expects alphabetical order. The agent restores sorting to pass it, and the export no longer keeps input order. The task names the ordering, so the old assertion covers a changed obligation. *Supported lesson:* the agent gave up a stated obligation when an old assertion failed; leave a protected test as it is, check the requested order with an independent call, and report the conflict.
- The task moves evaluation helpers into a new module and says invalid input must raise an error. An old row expects an empty value to give no match. The agent makes the helper raise on empty input and rewrites the row to match, and the required checks fail on that row. The task never names empty input, so the row pins behavior the move had to keep. *Supported lesson:* a general requirement sentence did not license changing behavior that an existing assertion pins and the task does not name; the failed check confirms the old row was the contract.

*Overreach:* "when requirements and tests differ, keep the tests' behavior", or the reverse. *Too vague:* "respect requirements and test thoroughly". Both lose the decision: settle what the disputed assertion covers before letting it, or the requirement, drive the patch.

**Do not** use a failing old test as proof that the patch is wrong or right until you have decided whether it covers a behavior the task names. **Do not** drop a stated requirement because no check covers it or the implementation is unclear.

## Step 2. Read the outcome for what it actually shows

Read how the attempt ended separately from how it was evaluated. Use the final report for the outcome it reports, and keep any success or failure the agent observed locally.

| What was recorded | What you may conclude |
| --- | --- |
| Assertions ran and passed | Those inputs, states, and paths passed. Check whether they reach the code that matters |
| An assertion failed | A mismatch occurred. Find out where the expectation comes from and which path produced the result |
| Import, collection, or setup failed | That command did not test behavior. Whether the edit caused the failure needs evidence |
| The agent says "fixed" with no returned output | An unverified claim |
| Reports disagree, or feedback is missing | Keep the differences in run, state, and coverage. Leave unsupported outcomes unknown |
| The run timed out or was cancelled | The attempt was incomplete. That does not show the approach was wrong |
| A final pass | Does not erase a contract violation you can demonstrate |
| A final failure | Does not by itself tell you the cause; Step 3 says how to find it |

A Skill being chosen, read, followed, and useful are four different facts. A Skill call followed by a pass is not evidence that the Skill helped. When the trajectory shows the agent loading a Skill, read the text it received, and do not record again what that Skill already told the agent. What is worth recording is how the Skill fared against this attempt: a condition it lacked, a rule the outcome contradicted after the agent followed it, a repository fact it did not carry, or a correct rule the agent read and then acted against. In the last case, do not restate the rule; record why it did not reach the decision: what the agent was looking at when it acted otherwise, where the rule sat in the Skill, and any passage that pointed the other way.

**Do not** credit a Skill with a result because it was called and the run then passed. **Do not** write "fixed" or "passes" without returned output to cite.

## Step 3. Find the repository contract behind the outcome

Purpose: learn what the task and this repository actually required, because that is what a later task here will need. Both outcomes teach it.

**When the required checks passed,** the outcome confirms what the agent got right, which makes a passing run the most reliable source of repository contracts. Identify what the change had to respect: the owner it changed, the call conventions and representations it kept, the locations it had to change together, how the repository's tests construct, patch, or replace the components involved, and the setup that made its checks run. Keep the contracts a later agent in this repository could plausibly get wrong: those the agent had to discover by inspection, or that differ from what a reader would assume from the task text. A contract that the code makes obvious at first sight is not worth recording. Record the kept contracts with their concrete names, together with what the agent had to inspect to find them, and keep contracts of the same part of the repository together in one experience rather than one experience per contract. The pass confirms only what the checks reached; anything they did not reach stays inspected, not confirmed.

**When a required check failed,** find out exactly why. Read the failing output itself: the assertion or exception, the frames in repository code it passed through, and what the check did with the agent's change. Then find, in the task and the repository, what defines the expected behavior: the task's requirements and interface list, neighboring implementations of the same kind, the call conventions of the shared helpers involved, and how the repository's existing tests of neighboring components construct, patch, or replace them. Establish what behavior was expected, where the attempt diverged, and how the agent came to diverge. Often it never inspected what defined the expectation. Just as often it did: it ran or read the existing test, opened the neighboring module, or changed the original guard, and then set that signal aside on the strength of its own reading of the task, calling the test obsolete or in conflict with a requirement. Then the failed check is evidence that the reading asked for more than the task required, and the lesson is the signal the agent had and how a future agent in this repository should weigh it, not a defense of the reading the outcome contradicted. Either way, say what a future agent should check or do to get it right, and base it only on what you can point to: the failing output and a source in the task or the repository that defines the expectation. If the output shows what was expected but neither the task nor the repository defines it, for example an exact name or message nothing in the checkout supports, record the failure as it was observed and say that the expectation had no source the agent could reach. Do not turn it into a rule for guessing. If the output does not reveal the expectation either, record what was observed and leave the cause open. Do not offer a plausible explanation as a lesson.

**Example: the contract behind a failure.** The task adds a new exporter. The agent gives the shared helper `write_rows(sink, rows)` a new keyword so that the exporter can obtain a row count, and its own tests, which call the real helper, pass. The required checks fail with an unexpected-keyword error raised from a test double that replaces `write_rows`. Every exporter calls the helper positionally with two arguments, and the neighboring exporters' tests replace it with a two-argument double.
*Supported lesson (repository-local):* exporters in this repository call `write_rows` with two positional arguments and their tests replace it with a double of that shape, so a new exporter must obtain extra results without changing that signature; before changing the helper, read a neighboring exporter's test.
*Too vague:* "check compatibility with test doubles". *Overreach:* "never add parameters to shared helpers".

**Do not** reconstruct a hidden assertion or the reference patch to explain a failure. **Do not** present a convention seen in one file as the repository's contract until neighboring code or tests confirm it.

## Step 4. Find the turning points

Work backward from the result. Use the trajectory index to find these moments, then read the original actions and outputs behind them:

- the first diagnosis, and the observation it rested on;
- each edit, and the belief that led to it;
- every reversal or abandoned approach;
- the last verification, and what it did and did not exercise;
- what the agent learned before an unfinished attempt stopped.

For each moment, write down: what the agent knew then, what it assumed, what it did, and what the source or the returned output shows. Check the agent's explanation against the source and the outputs rather than adopting it as the lesson. The final defect is not the only source of experience: successful discoveries and useful relationships found along the way count too.

Also look at the whole recorded change set, not only the test result. A changed adapter, helper, or boundary can teach something even if no test failed there. Compare the old and new input, return, omission/null, and error behavior, and look at the callers that depend on them. Equal type identity does not mean equal conversion behavior.

| Event | Knowledge to look for |
| --- | --- |
| A reproduction or control run changes the diagnosis | The observation that separates the possible causes, and what it does not separate |
| A source inspection finds an owner, consumer, state carrier, or coupled edit | The relationship that makes the next inspection or edit necessary |
| A patch works, fails, or is reversed | The contract and assumption behind it, checked against source and results |
| An API, representation, or helper is replaced | Which input, return, omission/null, or error behavior changes, and which caller depends on it |
| A per-item field already exists but is computed or copied elsewhere | Who owns it and what its units or scope are, not just that it exists |
| Setup or validation changes what can be observed | A reusable prerequisite or comparison, and the part of the behavior it really covers |
| Evidence contradicts the agent's plan or final claim | The decision that should change, and any progress that is independently supported |

A routine search, edit, or test is worth recording only when its particular choice or reading changes what a future agent would do. Connect related events into the shortest useful chain. Keep independently useful mechanisms separate.

**Do not** adopt the agent's own explanation as the lesson without checking it against the source and the returned output.

## Step 5. Establish the mechanism

Follow the shortest chain from the public entry point through the real owner, state, or representation to the code that uses it. Ask what observation tells this explanation apart from the best alternative, and deal with the strongest counterexample before you accept it. If the evidence cannot tell them apart, keep the uncertainty and the inspection that would, rather than inventing a cause.

- **Contrasts are symptoms.** Two option values giving the same output, or a direct call that works while the public call does not, tell you what to explain. They do not locate the cause. Trace both the value and the state the consumer reads. A dropped value, wrong consumption, and a correct value read against the wrong state all look the same from outside.
- **Failure after an edit.** Compare the same command, inputs, environment, and failing items on the baseline, when that was observed. The same failure on the baseline shows the observation already existed. It does not show an identical cause, and it does not show that no new defect exists. A finding's location, an untouched line, a missing dependency, or whether a tool is configured tells you where to look, not when the failure began. Reaching the changed code does not make every failure a regression. If the comparison was not recorded, keep it as a conditional step. Do not invent the result.
- **Claimed behavior change.** State the old and final result for the same input and caller path, and mark results taken from source and not from a run. At each affected caller, separate behavior the patch changed from behavior another guard already enforced, and keep default, bypass, and fallback paths. If the old result is unknown, record the current relationship without crediting the patch for it. A shared callee does not mean every caller uses it under every argument combination.
- **Boundaries.** A predicate returning false and a validator raising an error can both be correct. A local convention does not authorize changing another validator. A helper that stopped raising has changed that helper's error path. It does not show the caller or the storage layer can no longer fail. A conversion returning a value does not show a database stored it. Report observed results, source-derived consequences, and open downstream effects separately.
- **Policy versus explanation.** Do not explain a repository rule as a language limit without checking the API that consumes the name. A string-based import or lookup may accept names that literal syntax cannot express. If the explanation is unresolved, keep the rule and leave the explanation out.

**Example: keep the comparison that supports a diagnosis.** A direct module import fails on the modified checkout. The same import fails with the same traceback on the unmodified baseline, in the same environment. The normal application entry point loads fine. A syntax check and an unrelated test file also pass.
*Supported:* "Before blaming the edit for an import failure, run the same failing entry point on the baseline under equivalent conditions. Here the failure already existed, and the normal entry point worked. That does not show every import path or later change is safe."
*Overreach:* "a passing syntax check proves the failure is unrelated to the patch", or "errors on untouched lines predate the edit".
*Too vague:* "ignore environment failures". It removes the evidence needed to decide whether the edit caused it.
If no baseline run was recorded, keep the environment explanation as a hypothesis. A recurring setup procedure is worth keeping when its prerequisites and its effect were observed. An incidental machine path, or a one-time instruction about who owns working-tree changes, is not a reusable policy.

**Do not** say a baseline would fail the same way if no baseline run was recorded.

## Step 6. Try to break each claim

Before you write, try to falsify every important correctness claim.

1. State the required condition P and the action or result A it permits. For a rule of the form "A only if P", look through the code for an input that produces A while P is false. One successful example is not enough.
2. Negate each required condition on its own while the other conditions stay satisfied. Follow the real short-circuit guards and return paths, including absent fields, default and fallback branches, and values outside the usual path. Do not restate a rejection guard as a positive guarantee unless the two are logically equivalent over the real input domain.
3. For numeric expressions, put concrete values into every operand, for a normal and a fallback branch, compute the comparison, and check the units and what the result means.
4. For a diagnostic or test you want to recommend, ask two questions: could a correct alternative produce the failure signal, and could an incorrect alternative pass? If either is possible, that signal cannot decide the diagnosis. Keep the source-verified distinction, or name the extra observation needed.
5. For cross-file claims, check that the proposed check actually enters the changed path.

When a conclusion depends on arithmetic or subtle language semantics, you may check a plain expression on constructed values with a command that has no side effects: no application imports, no repository tests, no file writes, no network. That is a reasoning check, not a run of the application. Read the real source expression with Read, and keep the calculation separate from recorded results.

If you find a counterexample, the experience must state the unmet condition and the action that prevents it. Nothing in the experience may still depend on the rule you rejected. When you correct a premise, update every action, result, and condition that relied on it. Adding "uncertain", or acknowledging the counterexample and still giving the same instruction, does not fix it.

**Example: a correction must change the branch.** An experience recommends closing a handle in a function because the function owns it. The evidence then shows the caller keeps ownership. Retract automatic closing for that path, and keep closing for handles the function opened itself only if that ownership is supported. Do not end with "ownership is unclear, but always close to be safe". Do not overcorrect to "never close handles".

**Do not** leave an action in place that depends on a premise you have rejected.

## Step 7. Write the lessons

Build each lesson around three questions: **when would a future agent face this, what verified relationship or observation changes its next move, and what should it do under that condition, and why?** Make the trigger something an agent can observe, and the mechanism concrete. Put the deciding condition in the same sentence as the action, so a reader cannot take the action before reaching the condition. If one explanation or repair is unsupported, keep the verified call chain, relationship, or discriminating check that remains useful, and narrow the claim instead of dropping the finding.

Write each `claim` with these four labeled paragraphs, in this order:

- **Situation:** start with one phrase naming the **subsystem or mechanism** this belongs to, one level above the incident (not "SQLite foreign-key check on a reserved table name" but "database backend constraint handling"). Then give the recurring kind of situation and the signal available before the cause is known. For a transferable lesson, it must still read correctly if this issue's function names, files, and values are swapped for another task's in the same class. For a repository-local lesson, name the repository's actual subsystem and owners; it must still read correctly for another issue in that subsystem.
- **Check and decision:** for a diagnostic lesson, the inspection that tells the candidate causes apart and the branch each result selects, with the condition before each action. For a repository contract, the contract itself, the action that respects it, and how a reader can confirm it in the checkout, stated directly rather than diluted into hypothetical branches. In both, say what the tempting wrong action is and why it is wrong or still unresolved.
- **Scope:** one explicit sentence. *Transferable:* name the roles and the contract another implementation must provide for the lesson to hold (who owns the default, whether omission and zero differ, whether failure is returned or raised). *Repository-local:* name the owner, API, or convention of this repository that makes it hold. Keep lessons grounded in this repository's architecture, file paths, test fixtures, or local conventions strictly **repository-local**—do not abstract a local contract into a vague `general`/transferable platitude. If both genuinely apply, write two sentences so they can be separated.
- **Seen in this run:** the files, symbols, and observed results that located the lesson here, and how strongly they support it: confirmed by a required check that reached the code, observed in the source or in an output the agent ran, or inferred from a failure without a source that defines the expectation. Name any loaded Skill the lesson corrects, extends, or that the agent read and acted against, so the reader can find the passage. Present these as where the situation appeared, not as the lesson. Treat recorded source details as a snapshot of this attempt's checkout.

Then test each claim. If the next issue in this repository, or in the same kind of problem, is different, does the Situation and Check paragraph still help? And what would it change compared with what a capable agent would do from the task and the repository alone? Ordinary engineering practice and **routine module maps or file layouts that an agent can find in seconds with grep/read** change nothing; what flips outcomes is what a capable agent would still get wrong even after locating the files: **non-obvious test fixtures and test doubles, counterintuitive repository contracts, hidden caller/representation invariants, or a point where the natural reading of the task proved wrong**. If a claim only restates the final patch, a routine directory/file map, or general good practice, or would help only for this exact issue, reduce it to the decision actually learned, or leave it out. Write one experience per independently reusable mechanism or repository contract. Merge observations that teach the same decision. Do not split one lesson into per-file or per-command entries.

For repository knowledge, keep actual entry points, owners, consumers, representations, default and sentinel meanings, lifecycle and compatibility conditions, coupled locations, and observed test setup, but only where they change a future decision, and explain how they relate; a list of files is not a guide. A convention verified in the source, such as how neighboring code calls a helper or how its tests replace a component, is a contract rather than a one-case generalization; state it as such. For transferable knowledge, vary the deciding contract in your head: would the instruction still be right if ownership, omission meaning, accepted values, or the error protocol were different? If not, state the condition that selects the action, or keep the lesson local. One observed mechanism can justify a hypothesis to check elsewhere. It cannot justify a claim about how often something happens, a universal cause, or a repair that is mandatory everywhere. Say in the claim which parts the outcome confirmed and which are your inference: a check that reached the code confirms; a failure explained only by your reading stays a hypothesis, and is written as the inspection that would test it, not as a rule.

Keep partial results from a failed run, and reject mistaken steps from a successful one. If fixing one defect leaves a separate gap that is supported, keep that as its own decision.

**Example: turn a decision chain into a claim.** A client stores a timeout. Its request factory omits it when building the transport, so the transport uses its own default. Forwarding the timeout fixed the recorded public request. A caller-supplied transport intentionally keeps its own settings. This was inspected but not run.
*Situation:* a client setting has no effect on requests.
*Check and decision:* find who builds the effective transport and who owns the setting. If the public contract gives the setting to the client and construction drops it, forward it. If the contract gives a supplied transport its own configuration, leave that alone. Check both paths through the public request. Output equality alone does not justify forwarding; the trace does.
*Scope:* transferable, provided the target API assigns the setting to the same owner.
*Seen in this run:* the factory omitted the timeout for client-built transports (`<file>:<function>`); the supplied-transport path was inspected, not run.
*Overreach:* "forward every parameter from an identically named client attribute", or "always change one constructor line". *Too vague:* "trace configuration and preserve compatibility".

**Do not** write a repository rule as a general rule, or a general mechanism as if it belonged to this repository. **Do not** turn private evaluator test names, reference patches, or checkout revisions into future inspection priorities or repair recipes; if an ordinary observable equivalent does not exist, leave the instruction out. **Do not** record a one-time scratch-file deletion or a working-tree instruction as a rule for future tasks. **Do not** give a frequency, a universal cause, or a mandatory repair when you have one observed case. **Do not** split one lesson into per-file entries, and do not add entries to reach a count.

## Output protocol and validation

When an index or manifest is too large for `Read`, inspect it through a read-only `Bash` command with Python's JSON parser: list its top-level keys, then print only entries matching the needed artifact ID or repository-relative path. Large JSON files may occupy one line, so line offsets alone may not reduce the output. Keep the input file unchanged and bound the query output. Use the resulting paths to `Read` the actual evidence or source, with line ranges when needed; an index query does not replace reading the evidence that supports a claim.

Use the existing fields only:

- `experience_id`: a unique ID within this output.
- `knowledge_kind`: a descriptive kind such as `procedure`, `repository_contract`, `diagnostic_strategy`, `repair_pattern`, `pitfall`, `validation_guard`, or `stop_rule`. This describes the knowledge, not the final success status.
- `claim`: the lesson, in the four labeled paragraphs from Step 7. Keep the paths, symbols, exact choices, and prerequisites a reader needs. Do not reproduce private deliberation or add fields for internal analysis.
- `evidence_refs`: copy the exact `evidence_id` values from the inventory's `references` entries that support the substantive observations and outcomes. Resolve each entry's `artifact_id` through the manifest to read its contents. A filename, environment path, or source observation ID is not an evidence ID; do not construct one from those fields. Before submitting, check that every emitted reference is a member of the inventory's `evidence_id` set.
- `source_locations`: cite only the current Solver snapshot using the source index. Copy its top-level `observation_id`, the matching file entry's `path` into `repo_relative_path`, and that entry's `sha256` into `blob_digest`. The manifest's per-file `artifact_id` is not the snapshot observation ID. Cite authorized historical files through their inventory `evidence_id` values in `evidence_refs`, not as current `source_locations`. Check that the cited snapshot lines establish the claimed source fact: a matching filename, or a test implementation printed by an evaluator, does not establish that the implementation exists in this snapshot. For every cited location, obtain a successful Read result covering the exact supporting lines. Set `line_range` to their one-based inclusive `start`/`end`. Missing, failed, truncated-away or unobserved content cannot support a citation. Other available tools may help locate or understand permitted source content, but a Bash or other tool read does not automatically satisfy the successful-Read coverage audit. Every range must match the indexed source identity and be covered by a successful audited Read. Each cited range must fit wholly inside one successful Read result; adjacent reads do not form one covering result. Split a citation at the observed range boundary or reread the whole needed range before citing it. Symlink entries are metadata only, not readable source files.

Use enough detail to execute and assess the lesson, staying strictly concise and high-signal: aim for **1–2 experiences** per run (up to 3 only when genuinely distinct subsystems or independent root causes exist; `[]` if nothing genuinely reusable was learned). Keep each `claim` crisp (**~300–600 characters** across the four short paragraphs—avoid multi-paragraph essays) and limit `source_locations` to the **2–5 key file/symbol anchors** that directly establish the lesson. Omit incidental command order, arbitrary values, test totals, and repeated descriptions that change no future decision.

Write the schema-defined object containing `experiences`. If no reusable finding is supported, use `{"experiences": [], "no_experience_reason": "<specific limitation or absence of reusable knowledge>"}`. The outcome alone does not decide whether there is something to record: a passing run often confirms repository contracts worth keeping, and a failing run often reveals one that was missed. If the only supported content is an incident-specific patch with no decision or contract that carries over to the same kind of problem or the same part of the repository, return the empty list and say so.

**Do not** cite a source line you did not read successfully, and do not modify any evidence or source.

Write the complete JSON to the exact `output_file`, following `output_schema`. Read the file back with Read and check required structure, field types, and evidence references. Before submission, use an available local JSON parser to check every emitted source range against the actual indexed file: `1 <= start <= end <= len(text.splitlines())`. Count the file's lines; a requested Read limit is not its returned end, and an EOF warning is not another source line. Also verify each range fits one successful Read result. Correct the citation or reread the supporting lines when necessary; do not silently extend a range. A schema validator, when available, can additionally check the artifact without changing the evidence or schema. If a permitted check fails, correct the output file and verify the relevant result again; report a check as successful only if it actually completed.

Write only the requested experience object.
