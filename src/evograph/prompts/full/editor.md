# Task: maintain Skills from recorded experience

A Skill is a reusable guide that a coding agent reads at the start of a task: when it applies, what to inspect first, how each result changes the next step, and how to check the outcome. You are given experiences recorded from one finished attempt, and a view of the existing Skills. For each experience, decide whether to **update** an existing Skill, **skip** the experience, or **create** a new Skill, and produce the resulting packages.

A Skill is organized around a **subsystem or mechanism**, not around an issue. One Skill covers one repository subsystem (for example "how this repository's migration autodetector pairs and orders operations") or one general mechanism (for example "tracing an ignored option to the code that uses it"). Inside it, each *kind of problem* that the subsystem or mechanism produces is one **branch**: the signal, the inspection, the decision. The work in the steps below is to fold each experience into the right branch of the right Skill, so that every Skill becomes more useful without growing for its own sake, and none becomes a record of individual tasks.

## Inputs

- Experiences and public task: {{ experiences | json }}, {{ public_problem | json }}
- Evidence inventory and artifact locations: {{ evidence_inventory | json }}, {{ evidence_manifest | json }}
- Outcome reports: {{ test_report | json }}, {{ evaluation_reports | json }}
- Recorded actions and current source: {{ trajectory | json }}, {{ repository | json }}
- Repository identity: {{ repo_id | json }}
- Workspace map: {{ bank_context | json }}
- Original packages, read-only: {{ input | json }}
- Final packages, writable: {{ output | json }}
- Earlier packages, read-only: {{ history | json }}
- Version history and relations, read-only: {{ bank_graph | json }}

The workspace is a view, often only the few Skills nearest to this task, not every Skill that exists. You may edit only the supplied packages, and you may not assume access to others. The deliverable is the final package tree. No decision file or report is needed.

The version history contains:

- `active_skills`: current versions you may edit. Each gives an `original_directory` to read and an `editable_directory` to change.
- `historical_versions`: earlier versions, readable under their `read_only_directory`.
- `version_chains`: each Skill's versions from oldest to newest.
- `relationships`: a *revision* links a version to its next version; a *consolidation* links merged sources to the Skill that replaced them; a *derivation* only records that a Skill was published after another was used. A derivation helps you find related Skills. It does not mean replacement or better quality.

Follow its `reading_order`.

## Step 1. Restate each experience as a problem class, a subsystem, and a scope

Purpose: turn each experience from one issue's story into something that can be placed in a Skill. Do this before you look at any Skill.

- **Class.** What recurring situation is it? What signal, available before the cause is known, begins it? Which inspection separates the possible causes? Say it without this issue's function names, values, and fixtures.
- **Subsystem.** Which part of the repository, or which general mechanism, does it belong to? Name it one level above the incident: not "SQLite foreign-key check on a reserved table name" but "database backend schema and constraint handling".
- **Scope.** Is the knowledge *transferable* (it holds because of a mechanism any implementation with the stated roles would share) or *repository-local* (it holds because of this repository's owners, APIs, or conventions)? If an experience has both, split it into two parts.
- **Concrete details.** The files, symbols, and results from this issue show that the class appeared here. Keep them apart from the class statement; they are material for a short example or known location later. For a repository-local part, the owners, APIs, and conventions are the knowledge itself, not illustration: keep them with the contract.

Treat each experience as a candidate interpretation, not as an instruction. Read the public task's problem statement, requirements, and interfaces together, and keep every stated obligation in view. A test shows what was checked, not which obligations count; an unspecified implementation or consumer does not make a stated goal optional. Weigh an old assertion the same way in both directions: it yields to a requirement that names the behavior it pins, and it still holds when the task does not name that behavior, whatever the age of the test. Do not overturn an experience that drew this lesson from a failed check.

Group experiences that refine the same mechanism under the same conditions. Compare the actual first inspection, the invariant, the code that uses the value, and the required result. A shared file, or a broad question such as "who owns this", is not enough. Experiences with different mechanisms, first inspections, and completion checks belong to different Skills. A dropped override argument and a changed default in a delegation can enrich one value-flow procedure. A resource-release protocol with different state rules and a different first inspection is not another forwarding branch.

**Do not** carry this issue's function names, unstated private symbol names, patch steps, or one-off values into the class statement. Separate over-specific incident details from transferable verification traps (why a routine self-test passes falsely and what concrete check exposes the bug). If an experience only records how this issue was patched, with no decision or check that carries over, note that for Step 5.

## Step 2. Find the Skill the experience belongs to

Purpose: locate the existing Skill into which this experience can be written. Search with the class and subsystem from Step 1, not with the issue's vocabulary.

1. Read `experiences`, `public_problem`, `bank_context`, and `bank_graph` together in one parallel batch. From `active_skills`, shortlist the Skills whose subsystem or specific mechanism genuinely includes the experience (noting each one's name, description, `when_to_use`, scope, and version).
2. Read `SKILL.md` for those shortlisted candidates (batching `Read` calls in parallel), and open supporting `references/*` when the relevant branch points to them—do not dump-read every unrelated Skill and resource file in the workspace at once.
3. Ask which passage of the Skill already governs the experience's decision. The experience may sharpen that passage, correct it, or already be covered by it; look for it before you conclude that there is none. A Skill whose existing branches concern different problems in the same subsystem is still a candidate owner. Do **not** fold an experience into a broad catch-all `general` Skill ("check contracts, boundaries, and requirements") unless the experience specifically teaches a concrete, transferable mechanism that belongs there.

If more than one active Skill could carry the lesson, prefer the one whose subsystem or mechanism is broadest and still correct for the experience and its scope.

**Do not** choose a Skill by its title or by the issue's vocabulary alone. **Do not** treat the fact that a Skill was used in the attempt as proof that it owns the lesson; it shows only that it was used.

## Step 3. Read the history of the Skill you found

Purpose: learn what each candidate Skill is meant to solve and how it has changed, so that your edit fits its purpose and does not repeat or undo earlier work.

Examine the target candidate's evolution through `version_chains` and `relationships` in `bank_graph`, without reading every historical version of every candidate all at once. Start by comparing the current `SKILL.md` against the first version, the immediately preceding version, and any consolidation sources (using `wc -c` or targeted reads); when a rule changed, disappeared, or the Skill grew across revisions, open the specific intermediate version(s) under `historical_versions` needed to trace what was added, corrected, or removed.

History tells you what may go as well as what must stay. When the chain shows a Skill growing revision after revision, earlier edits have been appending a condition, an example, or a branch per task instead of folding each into what was there, and another addition of that kind deepens the specialization. Your update is the place to repair that. Read the revisions that added material, group the additions that state the same decision for different incidents, together with the new experience if it belongs with them, and rewrite each group as one statement around the condition they share. Remove examples whose lesson that statement now carries, caveats that repeat a condition stated elsewhere, and branches that a later revision generalized; keep an individual case only as a short example that teaches something the statement does not. The relationship notes in the version history ask you not to lose supported cases; that means keeping each case's decision reachable, not keeping its original sentences or its example. A decision that appears nowhere else stays.

Then ask:

- Does `when_to_use` still list class-level kinds of problem that match issue text, or has it become a list of one-issue symptoms, or has it stayed so narrow that it no longer matches the branches the body now has?
- Is the new content already in an earlier version that later disappeared?

An update that adds to an accumulating Skill without folding what is there, or that makes the package longer without adding an inspection, a branch, or a validation distinction, is not a refinement, even if every sentence in it is true.

| What the history shows | What to do |
| --- | --- |
| The current package or its resources already contain the same valid rule | Nothing to add. Improve access only if the rule is demonstrably unusable or hidden |
| The rule vanished, the experience supports it, and it fits the capability | Restore it in the current Skill, integrated with newer valid branches. Do not create a Skill and do not roll the file back |
| The rule moved into a consolidation target or related Skill | Read that Skill. Change it only if a real gap remains |
| The old rule was removed because its premise was wrong | Keep the correction. Do not revive the rule because the new wording resembles it |
| Old and new cases need different actions under conditions you can tell apart | Write both as conditional branches if they share a capability. Otherwise use different Skills |
| The package has drifted from its purpose | Recover the guidance that belongs to the purpose, keep valid newer cases that still fit, and add no unrelated purpose |
| Only an inactive duplicate is visible and its successor or reason for removal cannot be seen | Do not create a Skill just because the active text lacks the rule. If validity or ownership stays unresolved, leave that part out |

**Example: restore, do not recreate.** Version 1 validated explicit, omitted, and falsy values. Version 2 focused on overrides and dropped the falsy case, with no evidence against it. A new experience shows a failure on zero. Restore the missing-value contract check and its paired validation in the current Skill, and keep version 2's override checks. Do not create a "zero-option-loss" Skill, and do not replace version 2 with version 1.

**Example: keep the correction.** Version 2 replaced "normalize all lazy values on entry" with "normalize only in the consuming branch", because evaluating early was harmful. A later experience that mentions normalization does not justify bringing back the broad old rule. Compare the actual branch conditions first.

Only if a still-valid, independently useful capability has no current carrier at all may you reintroduce it. First rule out an equivalent active Skill and an invalidation of the old rule.

**Do not** bring back a rule that was removed because its premise was wrong. **Do not** edit or reactivate historical directories.

## Step 4. Verify the knowledge before it goes into a Skill

Purpose: verify every important claim you are about to write against original evidence, using targeted reads rather than re-reading the entire trajectory or all evidence files from start to finish. Use the anchors in `experiences` (affected files, symbols, failing assertions, and key steps) to inspect the specific slices of `test_report`, `evaluation_reports`, `trajectory` (with `offset`/`limit`), and `repository` source needed to confirm the action, the contract and observation that permit it, and the mechanism that connects them. Keep observed implementation, required behavior, and your interpretation separate. Repetition in the trajectory and in the experience is not independent support. Check outcomes against the reports, and mechanisms against the source and the recorded actions.

- For each API or caller you name, keep the condition that selects its path: omitted arguments, default modes, early returns, bypasses. A source map helps only if it keeps those distinctions.
- Before keeping a claim that the patch *introduced* an effect, find the old and final result for the same input and caller path. A caller reached by a route may already have enforced the same restriction. If the old result is unavailable, teach the verified current relationship instead.
- Test the premise whose failure would reverse the recommendation. Use the public contract, a verified owner-to-consumer relationship, or a relevant contrast, and check the nearest boundary case and the strongest counterevidence. Similar names, a passing unrelated test, and the absence of an explicit prohibition do not settle a conflict. An invented counterexample is a question, not execution evidence.
- If a premise is supported, keep its condition and action. If it is contradicted, remove or replace every instruction that depended on it. If it is unresolved, keep a diagnostic branch with the observation that would decide it, not a mandatory repair. One correction must not erase independently supported facts or methods, and a local pass does not waive an unmet requirement.
- Put the condition that licenses a recommendation immediately before it. If you only have a symptom, write an inspection with branches. Do not declare a cause and then ask the reader to confirm it.
- Keep the distinguishing check that makes the lesson work. Replacing a baseline comparison with a syntax check, a raw-boundary assertion with a parsed-token check, or a direct internal-representation check with a helper-only pass loses the guard.
- Keep a repository policy separate from a claimed language or runtime necessity. A repository can forbid a name that a dynamic API would accept.

Read results at the boundary they actually observe:

| Observation | What you still have to decide |
| --- | --- |
| Opposite option values give equal output, or a direct call works while the public call does not | Trace the value and the state through the code that uses them before choosing between dropped forwarding, wrong consumption, and wrong state. Output alone does not choose |
| A formatter, import, test, or type checker reports a location, even an untouched line | Find the path that produced it and compare the baseline when available. A patch can break an unchanged caller. A line number or tool status does not show cause |
| The same failing observation exists on an equivalent baseline | Report it as pre-existing. Do not infer identical causes, no masked new defect, or permission to ignore the changed obligation |
| A test reaches the changed code and fails | Check its expectation, setup, and producing path. Reaching the code makes it relevant, not automatically a regression or an obsolete test |

Equal outputs do not prove lost forwarding. A missing third-party import does not by itself prove an environment-only cause: changed imports, dependency declarations, versions, and initialization order can matter. A helper that no longer raises has changed its own error path, not the caller's or the storage layer's.

**Example: a longer Skill can still teach a weaker method.** The same import fails on patched and baseline source under equivalent conditions, while the normal entry point works. Separately, a check reports an untouched caller after its callee changed. An experience concludes that a passing syntax check, or an unchanged reported line, proves the edit is unrelated. *Correct maintenance:* keep the same-path comparison and the pre-existing observation it establishes, and trace the changed callee before you classify the untouched caller. *Insufficient edit:* delete the test names but keep "if syntax passes or the reported line is untouched, ignore it"; the invalid inference is still there. *Excess detail:* copy machine paths, test totals, and commands without explaining the comparison.

**Do not** claim the patch introduced a behavior without the old and final result for the same input and caller path. **Do not** write an instruction that depends on a premise you have rejected, and do not use "be careful" or "if tests pass" as a fix for a missing condition.

## Step 5. Decide what to do with each experience

Purpose: decide, for the verified experiences taken together, what goes into an existing Skill (**update**), what is already covered or not worth keeping (**skip**), and what, if anything, needs a new Skill (**create**). Account for every experience, but do not decide them one at a time: the experiences of one attempt usually come from one or two parts of the repository or one or two mechanisms, and experiences that share a home go into that home together, as one coherent edit. When some experiences have no home, ask whether together they make one Skill, not one Skill each; a new Skill should be worth its place because of everything it carries. There is no target number of Skills or words.

**Update.** If a Skill from Step 2 covers the experience's subsystem or mechanism, fold the experience into what the Skill already says. Look for the specific contribution: a sharper or wider condition on an existing branch, a corrected rule, a validation distinction, a known location, a restored rule from history, or, when the experience needs a different first inspection, a new branch. An update must still pass the checks in Step 3.

An update produces a better version of the Skill, not a longer record of it. Find the passage that already governs the experience's decision and rewrite that passage so that it covers the earlier cases and the new one together: widen its condition, sharpen its inspection, or correct its rule. If the new case is one more instance of a rule the Skill already states, the update is at most a sharper condition, or a short example that replaces a weaker one. After the rewrite, the Skill should read as if it had been written in one pass by someone who already knew everything it now contains; nothing in it should look like a note added for one task.

| Finding | Action |
| --- | --- |
| The Skill covers the subsystem and lacks a branch, condition, validation distinction, or location that the experience supports | Update: integrate it into the passage that governs the action, rewriting that passage rather than adding beside it, and keep the other valid branches reachable |
| An instruction in the Skill contradicts verified evidence | Update: correct that rule and the metadata and examples that depend on it |
| The attempt loaded the Skill and acted against a correct rule it states, at the decision the rule is about, or the rule is ambiguous there | Update its form, not its claim: remove hedging qualifiers (such as "if compatibility requires") that let the agent rationalize an exception, explicitly forbid the observed anti-pattern (e.g., normalizing/trimming raw output or testing only a proxy), state that the convention applies to newly added code too unless the task says otherwise, and place it before the decision |
| The Skill already says what the experience teaches, or the experience only adds an equivalent example | Skip |
| The Skill clearly covers the case but the attempt never loaded it | Skip. Whether a Skill is loaded is not decided by its body |
| Evidence cannot support the proposed rule, or the experience only records how this issue was patched | Leave out the unsupported part; keep the supported remainder, or skip if nothing remains |
| No visible Skill covers the experience's subsystem or mechanism, and the gate below passes | Create |

**Example: update or skip depends on the body.** A valid zero is lost in a wrapper because of a truthiness fallback. The current Skill says only "preserve defaults". *Update:* teach the reader to find the sentinel for "missing", tell it apart from a valid zero, choose the guard to match, and check both cases through the consumer. *Too little:* append "be careful with zero". *Too much:* create `zero-wrapper-fix` and copy the whole existing procedure. If the current body already gives that exact conditional check and the attempt never loaded the Skill, skip; if the agent read it and still dropped the zero, the check did not reach the moment the agent chose the fallback, and the update is to restate it in terms of that moment. A related experience about releasing partly acquired resources concerns a different first inspection and a different completion check, so it does not belong in the forwarding guide just because they share a file.

**Skip.** Skip is the right result whenever the Skill already gives a reader the decision the experience teaches, whether in the same words, as a more general rule the case clearly falls under, or in a branch an attempt that never loaded the Skill could not follow. It is also right when the experience only repeats guidance the agent received from a Skill it loaded, without recording why that guidance failed to reach the decision, or when what remains after verification belongs to this one incident. Name the sentence or rule that covers it. A topic appearing in the Skill is not the same as the lesson appearing: a vague line such as "consider defaults" may lack the actual condition and action, and then the experience is not covered. An edit that would not change what a future reader does is not worth making; it only lengthens the Skill and adds history the next editor must read.

**Create.** Create only when all four hold, and be able to say each in one sentence:

1. **Subsystem or mechanism.** The Skill covers a subsystem or mechanism, with a trigger a reader could match from a future issue's text. It is not named for, and does not fit only, the issue that produced the experience.
2. **No owner.** After reading the current and earlier bodies of the nearest active Skills in the view, none can take the lesson as a branch or a refinement without changing its purpose. A different symptom, file, or example inside the same subsystem or mechanism does not pass this test. For a repository contract, look first for a repository Skill of this repository whose area can take it; when the contract is an instance of a method a general Skill teaches, that Skill may own the method while only the local facts need a repository home.
3. **Distinct decision.** It teaches a first inspection and a decision that no existing Skill in the view teaches.
4. **Likely to recur.** You can name the kind of future task that would trigger it, other than a repeat of this issue.

If 2 fails, update. If 1 or 4 fails, reshape the lesson to the subsystem or mechanism level, or skip. When you do create, write a Skill at the subsystem level and put in it **only the branch this experience supports**, with the first inspection and validation that go with it. A Skill created at the wrong size costs every later task, because the reader must now choose between it and its neighbors, and it invites more one-issue additions.

**Do not** skip without naming the sentence or rule that already covers the experience, and do not edit a Skill merely because an experience is available. **Do not** create a Skill because the view is empty, because no title matches, or because the lesson is new to you, and do not create one Skill per experience. **Do not** create a new Skill for a problem in a subsystem that a visible Skill already covers, and do not create a narrower sibling next to a broader Skill.

## Step 6. Choose the scope and the home of each part

Purpose: put each piece of knowledge in a Skill whose scope fits it. A Skill's `scope` is either `general` or the exact `repo_id`. The view holds only general Skills and Skills for this repository. Scope limits what you may touch and where knowledge may go.

| Knowledge | Home |
| --- | --- |
| A mechanism, diagnostic comparison, or validation distinction whose roles you can state for any implementation | A `general` Skill. No paths, APIs, or tests of this repository. Leave the target's defaults, accepted values, ownership, and error protocol as things to check, not things to assume |
| Owners, consumers, representations, conventions, fixtures, or known pitfalls of this repository | A Skill scoped to `repo_id` that covers a broad area of the repository, such as a layer, a component family, or the configuration and command-line surface, not one feature or one issue. Concrete paths, symbols, and default conventions belong here directly—without hedging disclaimers |

Both homes matter, and a good bank keeps them in balance. Repository contracts are often what decides whether a later task in this repository is solved: how a shared helper is called, which representation a field uses, how the repository's tests construct, patch, or replace a component, which compatibility path must stay. General methods are what lets a lesson help in other repositories, and in this one when the next issue lands in a different area. When an experience carries a supported repository contract, keep its concrete names and the action that respects it in the repository Skill for that area, rather than reducing it to a general method; when the same experience also shows a method that holds beyond this repository, that method belongs in a general Skill. A repository Skill is the place the next task in that area will look, so it should be broad enough to be found and worth reading: before creating one, check whether an existing repository Skill of this repository could take the contract as a new branch, even if its current branches concern a neighboring feature, and widen its name, description, and `when_to_use` instead of adding a narrow sibling. A contract that a passing run confirmed through checks that reached it is better supported than one inferred from a failure; weigh them accordingly, and when they disagree, look for the condition that separates them.

An experience with both parts may update both homes when each gains independently useful guidance: the general Skill gets the mechanism, the repository Skill gets where and how it appears here. Do not repeat the same instruction in both. Use this test: if the repository's names and layout were changed, could a reader still follow the procedure by finding the stated roles? If yes, and no hidden local assumption remains, it can be general. If removing the names makes it vague or drops an essential contract, keep it local.

A general rule must carry the condition that selects its action. Returning false may be right for a classification predicate while raising is right for a validator. A platform selector may be explicit input in one API and intentionally ambient in another. Write these as branches that depend on the contract, not as universal policies learned from one run.

**Example: local and transferable parts of one finding.** A plugin loader uses registry R to pick implementation C; an unregistered plugin is never reached. The repository gives a stable registration API, and the public call confirms it works. *Local part:* name R, the registration API, C's role, and the public check that reaches it, in the repository Skill. *Transferable part:* when an extension is not reached, establish the dispatch and registration contract before adding another implementation, in a general Skill if one covers dispatch. *Too abstract:* "understand the plugin architecture". *Overgeneralized:* "all plugins must edit registry R", or "always register by importing the module". If a general dispatch Skill already has the transferable method, leave it alone and change the repository Skill only if it lacks R's contract. Do not create both from this finding.

Existing Skills keep their current `scope`. If a general Skill has been collecting local facts, move the local part into a repository Skill (or create one under the gate in Step 5) and leave the general Skill's contract general. For a new repository Skill, write `scope: {{ repo_id | json }}` literally; for a new general Skill, `scope: general`. Hold a high bar for creating or expanding `general` Skills: only create or update a `general` Skill when the lesson teaches a genuinely cross-repository, operationally specific mechanism or verification trap—never for generic advice or a repository-local contract with names stripped out.

**Do not** put this repository's paths, APIs, or tests into a general Skill, and do not use another repository's facts in any Skill. **Do not** change the `scope` of an existing Skill. **Do not** create a general Skill out of repository names, and do not create both a general and a repository version of the same capability.

## Step 7. Write the metadata

Purpose: make the Skill findable and recognizable from the text of a new issue. A reader sees the metadata first and uses it to decide whether to open the Skill, and the metadata is matched against the text of a new issue, so it must make sense without the body and must use the words an issue would use. Only these YAML fields: `name`, `description`, `when_to_use`, `scope`.

- `name`: a stable name for the subsystem or mechanism. Not an issue ID, not a single function or file, not a string of failure adjectives. If the name would stop describing the Skill after the next related issue, it is too narrow. Keep an existing package's name when you refine it.
- `description`: the subsystem or mechanism, and the kinds of problem the Skill helps with, in one or two sentences. Name the subsystem and its main concepts in the vocabulary of the repository and of issue reports.
- `when_to_use`: the **kinds of task and change patterns** the Skill covers, written as a compact list (**3–5 narrow items, ~150–350 chars**) in the words an issue uses **before coding or test failures occur**, with exclusions that prevent misuse. Name concrete pre-solve signals ("changing serialized, HTML, or CLI output", "migrating an internal struct or API representation", "changing behavior pinned by existing tests")—never catch-all phrases like "changing behavior or public APIs" that match nearly every task. Keep the list strictly bounded to the single mechanism or subsystem the Skill owns; do not widen a general Skill's `when_to_use` to swallow unrelated topics.

**Do not** name or describe a Skill after one issue, and do not put issue IDs or task IDs in the metadata. **Do not** add an item to `when_to_use` that only names this issue, and do not leave `when_to_use` unchanged when you add a branch whose kind of problem it does not mention. **Do not** add YAML fields other than the four above.

## Step 8. Write the body

Purpose: give a reader in the middle of a task a body that changes its decisions quickly and does not grow with every issue. Write for a future agent that has its own task, its repository, and this package, with no trajectory and no other Skill loaded. Rewrite the section you change instead of appending an incident story, and keep title, metadata, procedure, examples, checks, and linked resources aligned.

Apply a clear three-tier bar when writing or condensing:
- **Strip over-specification:** issue-specific patch recipes, unstated private field or helper names, and one-off hardcoded fixtures that will not transfer.
- **Strip filler:** routine habits a capable agent already follows from the task and repository alone (directory listings, routine module maps that grep/read finds in seconds, standard test commands, "check all callers", "handle edge cases", "run `git diff --check`").
- **Keep high-leverage guidance from both passing and failing runs:**
  - **Non-obvious contracts, test doubles, & fixture traps** (highest priority): counterintuitive repository conventions, family-specific test doubles/stubs/fixtures, coupled consumers/layers that must change together, and exact representation/serialization/default rules that an agent can easily get wrong even after locating the right files.
  - **Anti-pattern guards & verification traps** (from failures or mid-run mistakes): name the tempting wrong default, explicitly forbid it (`Do NOT ...`, applying to new code too unless the task explicitly asks otherwise), explain why routine self-testing gives a false pass, and give the concrete distinguishing check.
- **No disclaimers or lawyerly hedging:** Never soften a verified rule with empty disclaimers ("verify against the current checkout", "some modules may", "if compatibility requires"). Either state the default rule and its concrete boundary directly, or omit it.

- Use this shape: (1) a short opening stating the subsystem/mechanism and default entry point; (2) concrete **default rules & branches** (combining verified playbooks with explicit anti-pattern prohibitions); (3) **distinguishing checks** that catch false passes; (4) a short list of key locations only if not already named inline. A reader—whether a smaller or stronger model—should reach an actionable rule on the first screen.
- Keep every `SKILL.md` **single-purpose, lean, and scannable in one pass (target ~2,000–3,500 chars, hard cap 5,000 chars)** so both smaller and stronger models can read and act on it without losing the key rule in noise. When a repository Skill accumulates subsystem-specific checklists, long maps, or multi-branch details, proactively split that detail into topic-named `references/<topic>.md` files and leave a clear one-line routing pointer in `SKILL.md` telling the reader when to open each reference. If a `general` Skill already covers the mechanism or is near 3.5–4 KB, **default to `skip`** for marginal extra branches—only update it to correct a wrong rule or replace a weaker passage without growing its length, and put repository-specific quirks in the repository Skill instead. Never turn one `general` Skill into a catch-all encyclopedia.
- When you update, fold the new case in by sharpening an existing branch or replacing a weaker passage; add a new branch only when the case needs a genuinely different first inspection within the same mechanism. If an existing Skill has accumulated unrelated mechanisms, keep it focused rather than appending another section. Then reread the whole package and remove or condense whatever the change made redundant.
- Put issue-level examples and known locations in a short list at the end only when they teach something the rule above does not.
- State repository contracts, entry points, and defaults directly as actionable conventions (do not add boilerplate disclaimers like "verify against the current checkout").
- Put setup before the first action that depends on it: how to find the interpreter, dependencies, and fixtures. Do not turn one observed absolute path or test count into a rule. Whether to keep a new test or script depends on the future task's permissions, not on a scratch file that was deleted in this run. Require an order only where it protects a real dependency.
- A worked example should show why two similar situations need different actions, not retell the source incident. Validate an executable example against the real API when the environment allows. A stub of the target proves nothing about the real import or method, and a parser check proves syntax only. If you cannot run it, keep a source-supported example and say what was not run.
- Move long maps or procedures into `references/` only when the relevant branch links to them and says when to read them. A scripts directory is optional: give each script's inputs, prerequisites, effects, outputs, and how to read failure, and check it when feasible.

A compact example of structure and metadata:

````markdown
---
name: distinguish-missing-values
description: Preserve valid explicit values when choosing a default at an API boundary.
when_to_use: Use when an explicit value unexpectedly becomes a default, a falsy value such as zero or an empty string is treated as missing, or a wrapper and a direct call give different results for the same argument. Not for failures where the value arrives unchanged.
scope: general
---
# Preserve explicit values

Identify the public contract for omission and the code that applies the default.
Trace one affected explicit value to that code. If a guard replaces it, compare
the guard with the omission contract before editing.

If None alone means omitted and zero is valid, use a sentinel-specific branch and
check both inputs through the public call. If zero intentionally means default,
keep that contract. If the value already arrives unchanged, stop changing
forwarding and inspect consumption instead.
````

**Do not** append "Case 1 / Case 2" sections or one example per issue. **Do not** copy the trajectory, private evaluator test names, reference patches, task IDs, absolute machine paths, or test totals into a Skill. **Do not** write disclaimers or hedging ("verify against the current checkout", "some modules may", "if compatibility requires")—state the default rule directly or leave it out. **Do not** make a package longer without adding a concrete playbook step, contract, or distinguishing check, and do not drop a rule that changes what a reader does while rewriting a section.

## Step 9. Check the result

Purpose: confirm that each changed or created package works as a guide and does not have the three common faults. For each changed package, walk through one task it should serve and one nearby task that needs a different action, using only that task, its repository, and the package. Can the reader recognize the trigger, make the decisive observation, interpret both outcomes, choose the branch, keep the contract, and check completion? Which sentence stops the tempting wrong action in the nearby case? If the text allows the same wrong decision, add the missing condition. Put concrete values into examples and check that the prose, the expected result, and the action agree. For a general package, also vary a local contract such as the default, the accepted values, or return-versus-raise; the reader must check it before acting. Read the trigger, procedure, and stop conditions as one decision process: none may override an earlier valid branch, and none may choose a cause from an output or a line number. Do not say every old case survived just because some old sentences remain.

Then run three checks on every changed or created package:

1. **Redundancy:** does another active Skill in the view teach the same inspection under the same conditions?
2. **Over-specification vs. empty filler:** compared with earlier versions, are the name and `when_to_use` at the subsystem/mechanism level using pre-solve task signals? Did this edit avoid both one-issue patch recipes and empty filler, and confirm that condensing did not strip a distinguishing verification check while leaving vague advice behind? If it grew, name the inspection, branch, or distinguishing check the growth carries; otherwise condense.
3. **Scope:** does every sentence belong to the package's scope, with no local fact in a general Skill and nothing from outside `repo_id` in a repository Skill?

If a check fails, revise the edit or leave it out. For each new package, be able to say what decision it adds and why no existing Skill could carry it. Reread every sentence that links a cause to an action, and delete an unsupported implication instead of attaching a disclaimer. Check that each changed validation or stop clause still permits the original Skill's other valid branches.

## Package protocol

Purpose: produce a valid package tree. `output` initially holds copies of the current packages. Edit those copies, and add complete new packages there when warranted. Keep the supplied directory keys for existing packages; they may be internal IDs, not YAML names. For a new package, choose a descriptive unused directory name and use it as the YAML `name`.

Serialize free-text YAML metadata as quoted strings or block scalars, including descriptions without punctuation. JSON-escaped strings are valid quoted YAML scalars, so a local JSON serializer can build them without manual escaping. Read back and parse the frontmatter before submitting when a parser is available. Valid formatting is separate from correct content.

Every package needs `SKILL.md` and may have `references/` or `scripts/`. When an index or manifest is too large for `Read`, inspect it through a read-only `Bash` command with Python's JSON parser: list its top-level keys, then print only entries matching the needed artifact ID or repository-relative path. Large JSON files may occupy one line, so line offsets alone may not reduce the output. Keep the input file unchanged and bound the query output. Use the resulting paths to `Read` the actual evidence or source, with line ranges when needed; an index query does not replace reading the evidence that supports a claim.

Check YAML fields, existing directory identities, new names, links, and output paths. Read the actual files back rather than reporting intended changes. Write only complete packages under `output`; leave unchanged packages as they are. If no supported addition or correction remains, leave the whole tree unchanged.

**Do not** rename or delete an existing package directory, edit the original or earlier packages, or write decision files or reports.
